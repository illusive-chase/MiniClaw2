"""Category-aware launch instruction composer.

Each agent launch gets a system-prompt-shaped block describing the
materialized lane filesystem, the preview contract the node must
satisfy, the category-specific write rights (regular / planning /
review), and — for review nodes — the brief inline plus a pointer to
``human-review.md`` for human-interact reviews. The anti-self-poisoning
guidance footer is appended last within that instruction block. The provider
then adds an explicit node-task boundary before the node prompt.

Templates use ``<<TOKEN>>`` placeholders so literal JSON braces in
the examples render verbatim. Substitution is plain ``str.replace``.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from .artifacts import (
    ALLOWED_ARTIFACT_SUFFIXES,
    MAX_ARTIFACT_BYTES,
    MAX_ARTIFACTS_PER_NODE,
    MAX_ARTIFACTS_TOTAL_BYTES,
)
from .domain import (
    COLD_START_AGENT_OP_KIND,
    ArtifactMode,
    Category,
    Node,
    NodeKind,
    ReviewSubtype,
)
from .materialize import GRAPH_DIRNAME
from .model_catalog import list_model_presets

_PROMPT_DIR = Path(__file__).with_name("prompts")

_CATEGORY_REGULAR = "category_regular.md"
_CATEGORY_PLANNING = "category_planning.md"
_CATEGORY_AGENTIC_REVIEW = "category_agentic_review.md"
_CATEGORY_HUMAN_INTERACT_REVIEW = "category_human_interact_review.md"
_ANTI_SELF_POISONING = "anti_self_poisoning.md"
_SHARED_HOST_PROCESSES = "shared_host_processes.md"
_SUBAGENT_SYNCHRONICITY = "subagent_synchronicity.md"
_PRINCIPLE_INIT = "principle_init.md"
_LIBRARY_INIT = "library_init.md"
# Each provider reaches ask-user through a different surface: claude has a
# documented built-in tool, codex gets a self-injected dynamic tool with no
# documentation of its own. One block cannot serve both without naming a
# tool that hallucinates on the other provider.
_QA_MODE_BY_PROVIDER = {
    "claude": "qa_mode_claude.md",
    "tclaude": "qa_mode_claude.md",
    "codex": "qa_mode_codex.md",
    "agy": "qa_mode_agy.md",
}


_ARTIFACT_DEFAULT = """\
Artifacts are **not** expected from this node. Publish one only if the
turn's prompt explicitly asks for a file to show the human.\
"""

_ARTIFACT_MARKDOWN = """\
**This node must publish at least one Markdown artifact.** The user asked
for a written deliverable from this turn, so the "only when explicitly
requested" default does not apply — this is that request. Write it as one
or more `.md` files and declare each one in your preview's `artifacts`.

Write it for a reader who was not in this session: state the outcome
first, then the reasoning. It is a publication, not a session log.\
"""

_ARTIFACT_HTML = """\
**This node must publish an HTML artifact.** The user asked for a
rendered deliverable from this turn, so the "only when explicitly
requested" default does not apply — this is that request. Write a single
self-contained `.html` file — inline all CSS and JS, embed images as data
URIs, reference no external asset — and declare it in your preview's
`artifacts`.

Mind the 2 MiB per-file cap: embedded data URIs count toward it. Reach
for HTML when the content genuinely needs rendering (a diagram, a table
that must be scanned, a layout); otherwise Markdown reads better.\
"""

_ARTIFACT_CUSTOM = """\
**This node must publish an artifact matching the user's specification
below.** The user asked for a deliverable from this turn, so the "only
when explicitly requested" default does not apply — this is that request.

The user's specification, verbatim:

<<artifact_spec_quoted>>

The framework constraints above still bind and outrank the specification:
declared files must end in `.md`, `.json`, `.html`, or `.svg`; at most 16 files;
2 MiB per file; 8 MiB per node. If the specification asks for a format
outside those suffixes, produce the closest allowed one and say so in
your preview's `summary` rather than failing silently.\
"""

_ARTIFACT_REQUIREMENTS: dict[ArtifactMode, str] = {
    ArtifactMode.DEFAULT: _ARTIFACT_DEFAULT,
    ArtifactMode.MARKDOWN: _ARTIFACT_MARKDOWN,
    ArtifactMode.HTML: _ARTIFACT_HTML,
    ArtifactMode.SVG: (
        "Produce one or more SVG files in the artifact output directory named "
        "above and declare each bare filename in your preview's `artifacts`. "
        "Keep SVG self-contained with inline styles and no external dependencies."
        "SVG 仅按图片展示，脚本、链接交互和外部资源不可用；"
        "需要图片或字体时使用 data URI，需要交互时应选择 HTML 模式。"
    ),
}


@lru_cache(maxsize=16)
def _load_template(name: str) -> str:
    return (_PROMPT_DIR / name).read_text(encoding="utf-8")


def _template_for_node(node: Node) -> str | None:
    if node.kind is not NodeKind.AGENT:
        return None
    # Checked ahead of the category so a cold start cannot pick up the regular
    # block by virtue of being category=regular.
    if node.agent_op_kind == COLD_START_AGENT_OP_KIND:
        return None
    if node.category is Category.PLANNING:
        return _load_template(_CATEGORY_PLANNING)
    if node.category is Category.REVIEW:
        if node.subtype is ReviewSubtype.CODE_REVIEW:
            raise ValueError("code_review nodes must bypass launch prompt templates")
        if node.subtype is ReviewSubtype.HUMAN_INTERACT_REVIEW:
            return _load_template(_CATEGORY_HUMAN_INTERACT_REVIEW)
        return _load_template(_CATEGORY_AGENTIC_REVIEW)
    return _load_template(_CATEGORY_REGULAR)


def _lane_path(node: Node) -> str:
    lane_id = node.planspace_id or ""
    return f"{GRAPH_DIRNAME}/{lane_id}".rstrip("/")


def _substitutions(
    node: Node,
    lane_path: str | None = None,
    outputs_path: str | None = None,
    store_root: Path | None = None,
) -> dict[str, str]:
    subs: dict[str, str] = {
        "lane_path": lane_path or _lane_path(node),
        "node_id": node.id,
        "lane_id": node.planspace_id or "",
        "outputs_path": outputs_path or "",
        "artifact_requirement": build_artifact_requirement(node),
    }
    if node.category is Category.PLANNING:
        subs["planning_model_preset_id"] = node.model_preset_id or ""
        subs["active_model_presets"] = "\n".join(
            "- "
            f"model_preset_id={json.dumps(preset.id)}: "
            f"provider={json.dumps(preset.provider)}, "
            f"model={json.dumps(preset.model)}"
            for preset in list_model_presets(store_root=store_root)
            if preset.status == "active"
        )
    brief = node.brief
    if brief is not None:
        subs["brief_check_what"] = brief.check_what
        subs["brief_expected"] = brief.expected
        subs["brief_abnormal"] = brief.abnormal
    return subs


def build_category_launch_block(
    node: Node,
    *,
    lane_path: str | None = None,
    outputs_path: str | None = None,
    store_root: Path | None = None,
) -> str:
    """Return the category-aware launch instruction block for ``node``.

    Returns an empty string for op nodes (they do not get a launch
    block — ops do not call a provider).
    """
    template = _template_for_node(node)
    if template is None:
        return ""
    rendered = template
    for token, value in _substitutions(
        node,
        lane_path,
        outputs_path,
        store_root,
    ).items():
        rendered = rendered.replace(f"<<{token}>>", value)
    return rendered.strip()


def build_dependency_launch_block(
    node: Node,
    *,
    lane_path: str | None = None,
    foreign_hosts: dict[str, str] | None = None,
) -> str:
    """Return a launch block that names declared dependency previews.

    The graph already carries ``scheduled_deps`` as structured state. This
    block makes that state explicit in the provider prompt so the agent does
    not need to discover its upstream preview paths by enumerating the lane.
    """
    deps = [
        dep.strip()
        for dep in node.scheduled_deps
        if isinstance(dep, str) and dep.strip()
    ]
    if not deps:
        return ""

    lane = lane_path or _lane_path(node)
    lines = [
        "# MiniClaw2 — scheduled dependency index",
        "",
        "This node has declared dependency parents. Read these previews before "
        "using upstream work as context:",
        "",
    ]
    for dep in deps:
        lines.append(f"- `{dep}` -> `{lane}/nodes/{dep}/preview.json`")
        label = (foreign_hosts or {}).get(dep)
        if label:
            lines.append(
                f'  (This dependency ran on another device, "{label}". Its preview '
                "and artifacts are synced here, but any absolute paths and "
                "environment details it mentions belong to that device and do not "
                "apply here.)"
            )
    lines.extend([
        "",
        "If a dependency preview points to transcript details or artifacts, "
        "inspect the sibling files under that same dependency directory.",
    ])
    return "\n".join(lines)


def build_principle_init_block(principles_dir: str) -> str:
    """Return the principle-author preset with its directory substituted.

    Used only for agent nodes with ``agent_op_kind == "principle_edit"``.
    """
    template = _load_template(_PRINCIPLE_INIT)
    return template.replace("<<principles_dir>>", principles_dir).strip()


def build_library_init_block(principles_dir: str, skills_dir: str) -> str:
    """Return the librarian preset with both library roots substituted."""
    template = _load_template(_LIBRARY_INIT)
    return (
        template.replace("<<principles_dir>>", principles_dir)
        .replace("<<skills_dir>>", skills_dir)
        .strip()
    )


def _blockquote(text: str) -> str:
    """Prefix each line with `> ` so arbitrary user text cannot break out."""
    return "\n".join(
        f"> {line}" if line.strip() else ">"
        for line in text.strip().splitlines()
    )


def build_artifact_requirement(node: Node) -> str:
    """Return the artifact-requirement paragraph for this node's mode."""
    mode = node.artifact_mode
    if mode is ArtifactMode.CUSTOM:
        return _ARTIFACT_CUSTOM.replace(
            "<<artifact_spec_quoted>>",
            _blockquote(node.artifact_spec),
        )
    return _ARTIFACT_REQUIREMENTS[mode]


def build_cold_start_artifact_block(node: Node, *, outputs_path: str) -> str:
    """Describe explicit deliverables without requiring a lane or agent preview."""
    if node.artifact_mode is ArtifactMode.DEFAULT:
        return ""
    if node.artifact_mode is ArtifactMode.CUSTOM:
        requirement = (
            "必须生成符合以下用户规格的产物（原文）：\n\n"
            f"{_blockquote(node.artifact_spec)}\n\n"
            "用户规格不能覆盖上述文件限制；若要求的格式不受支持，"
            "请生成最接近的允许格式，并在最终回复中说明。"
        )
    else:
        requirement = {
            ArtifactMode.MARKDOWN: (
                "必须生成至少一个 `.md` 文件，先写结果，再说明依据，"
                "面向未参与本次执行的读者，而不是记录会话流水。"
            ),
            ArtifactMode.HTML: (
                "必须生成一个自包含的 `.html` 文件，内联 CSS 和 JS，"
                "图片使用 data URI，不引用外部资源。"
            ),
            ArtifactMode.SVG: (
                "必须生成至少一个自包含的 `.svg` 文件，"
                "使用内联样式，不依赖外部资源。SVG 仅按图片展示，"
                "脚本和链接交互不可用，图片或字体请使用 data URI。"
            ),
        }[node.artifact_mode]
    allowed_suffixes = "、".join(
        f"`{suffix}`" for suffix in sorted(ALLOWED_ARTIFACT_SUFFIXES)
    )
    return (
        "# MiniClaw2 — 产物交付契约\n\n"
        f"用户已明确选择 `{node.artifact_mode.value}` 产物模式，"
        "本次执行必须交付对应文件。\n\n"
        f"请将最终文件直接写入以下输出目录，不要放入子目录：\n\n{outputs_path}\n\n"
        f"允许的后缀为 {allowed_suffixes}；最多 {MAX_ARTIFACTS_PER_NODE} 个文件，"
        f"每个文件不超过 {MAX_ARTIFACT_BYTES // (1024 * 1024)} MiB，"
        f"总计不超过 {MAX_ARTIFACTS_TOTAL_BYTES // (1024 * 1024)} MiB。\n\n"
        f"{requirement}\n\n"
        "框架会自动收集并发布该目录中的合规文件，无需另写预览文件或产物声明。"
        "该目录仅存放最终交付物，不要存放临时文件。"
    )


def build_qa_mode_block(node: Node, *, provider: str) -> str:
    """Return the provider-specific ask-user block for Q/A-enabled nodes.

    Codex needs the dynamic tool's usage spelled out — MiniClaw2 injects
    ``ask_user`` itself and the model has no other documentation for it.
    Claude already documents ``AskUserQuestion``, so restating the schema
    there only competes with the real thing; a reminder is enough.
    """
    if node.kind is not NodeKind.AGENT or not node.qa_mode:
        return ""
    template = _QA_MODE_BY_PROVIDER.get((provider or "").lower())
    if template is None:
        return ""
    return _load_template(template).strip()


def shared_host_processes_block() -> str:
    """Return the guidance protecting co-resident processes from broad kills.

    Agents run with permissions bypassed on the same host as the human's
    own MiniClaw2 dev server. A pattern kill (`pkill -f vite`) matches
    that server too, taking :5173 down mid-session while the backend
    stays up — so the failure reads as a frontend bug rather than as
    something an agent did.
    """
    return _load_template(_SHARED_HOST_PROCESSES).strip()


def subagent_synchronicity_block() -> str:
    """Return the guidance ruling out fire-and-forget subagent dispatch.

    A node's turn is reaped when the agent stops calling tools, so a
    dispatch that reports back through a post-turn notification never
    lands: the window closes first. Three nodes in one lane each burned
    their retries re-dispatching background subagents that could not
    answer, so the constraint is stated rather than left to be
    rediscovered.
    """
    return _load_template(_SUBAGENT_SYNCHRONICITY).strip()


def anti_self_poisoning_block() -> str:
    """Return the durable-preview guidance footer.

    Appended last in the framework instruction block so the guidance is
    fresh in the agent's context when it sits down to write previews. The
    provider places the explicit node-task boundary and node prompt after it.
    """
    return _load_template(_ANTI_SELF_POISONING).strip()

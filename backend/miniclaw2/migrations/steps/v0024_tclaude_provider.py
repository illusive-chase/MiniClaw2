from __future__ import annotations

from ..sdk import Migration, MigrationContext


# Keep the upgrade deterministic across hosts and independent of later edits
# to the starter catalog. Existing user presets and defaults take precedence.
TCLAUDE_PRESET = {
    "id": "tclaude-opus",
    "label": "TClaude Opus",
    "provider": "tclaude",
    "model": "opus",
    "description": "使用 TClaude 的 Opus 模型别名与独立配置目录。",
    "model_provider": None,
    "service_tier": None,
    "reasoning_effort": "high",
    "status": "active",
}


def upgrade(context: MigrationContext) -> None:
    for relative in context.paths("config.json"):
        config = context.read(relative)
        presets = config["model_presets"]
        if any(preset["id"] == TCLAUDE_PRESET["id"] for preset in presets):
            continue
        presets.append(dict(TCLAUDE_PRESET))
        context.replace(relative, config)


def verify(context: MigrationContext) -> None:
    from ...global_config import GlobalConfig

    for relative in context.paths("config.json"):
        GlobalConfig.model_validate(context.read(relative))


MIGRATION = Migration(
    source=23,
    target=24,
    scopes=("shared",),
    summary="支持 tclaude provider，并为已有模型目录补入 TClaude Opus 预设",
    contract="miniclaw2/store/v24:tclaude-provider-v1",
    upgrade=upgrade,
    verify=verify,
)

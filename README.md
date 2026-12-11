# MiniClaw2

A minimal coding-agent wrapper with a graph-oriented web GUI. The Python
backend wraps provider adapters for Claude Code and TClaude (native `claude` /
`tclaude` CLIs driven over a PTY) and Codex (`codex app-server`) over FastAPI +
WebSocket, paired with a React + Vite + React Flow frontend.

## Architecture

```
┌──────────────────────┐  REST / WebSocket  ┌──────────────────┐  provider adapter
│ React Flow workspace │ ─────────────────▶ │ FastAPI gateway  │ ───────────────▶ native `claude` CLI (PTY + JSONL)
│     (frontend/)      │ ◀───────────────── │    (backend/)    │ ───────────────▶ Codex app-server
└──────────────────────┘      events        └──────────────────┘   tool / messages
```

- **Backend** (`backend/miniclaw2/`) — a `Project` / `Node` /
  `HumanGate` domain model persisted to disk as JSON + JSONL. Each
  user prompt becomes a fresh agent `Node` using the project's selected
  provider. Provider conversation continuity is explicit rather than
  implicit: a node starts a new Claude session or Codex app-server
  thread unless it is launched with `resume_from_node_id`. A
  `NodeRunner` drives the state machine (`queued -> running [<-> waiting]
  -> done|error|cancelled`, with `awaiting_human_input` for human
  review nodes),
  translates provider messages into a small event union over WebSocket,
  persists every event to `events.jsonl` before pushing, injects output
  and category-specific launch contracts, and reaps graph previews after
  terminal transitions. Programmatic checks
  run as `verifier` nodes: deterministic scripts with normal node
  previews and error states.
- **Frontend** (`frontend/`) — a projects landing page plus a
  single-project React Flow canvas. The canvas materializes project root,
  agent/verifier, op, context, error-terminal, and planspace-lane nodes
  with dependency, timeline, resume, loads, and op-chevron edges. New
  work is created from direction controls and virtual-node actions. The
  selected item drives a polymorphic `SidePanel`
  (`AgentPanel`, `ContextNodePanel`, `PlanspaceFilePanel`, `OpPanel`,
  `ProjectPanel`) rather than the old fixed `NodeDetail`
  tabs. Assistant output is markdown-rendered (`react-markdown` + GFM +
  `highlight.js`); inline tool activity has collapsible output panels;
  pending ask-user (both providers) and permission (Codex only)
  requests render inside the agent panel; human-review prose requests
  render in the node surface; and WebSocket reconnect replay is handled
  by `ws.ts`.
- **Project and ContextSpace context** — a project-root `CONTEXT.md` is
  always loaded when present and injected provider-neutrally. If the
  project is bound to a ContextSpace, the launch also snapshots the
  active ContextSpace sources according to their manifests into
  `$MINICLAW_HOME/contextspace/snapshots/<bundle-id>.json`. Project
  `CONTEXT.md`, global plugs, and principle plugs are injected according to
  their declared mode. Planspace plugs are manifest-only; the agent reads
  their materialized graph lane instead. The node records
  `context_bundle_id`, `context_bundle_path`, and launch settings for audit.
- **Principles and Agent Skills** - principles are user-wide behavior guidance
  injected eagerly through context bundles. The librarian authors or refines
  principles and native Agent Skills from a user seed, validating exactly one
  changed entry and recording its content hash. Native Agent Skills live under
  `contextspace/skills` and can also be imported without format conversion.
  A source containing multiple `SKILL.md` files imports atomically as a package;
  selecting one package member attaches the complete package, while
  `metadata.requires.siblings` dependencies are resolved recursively. Skills
  are made available per node through Claude's plugin directory or Codex
  app-server's per-process extra skill roots. Launch settings record content
  hashes, paths, attachment provenance, materialization outcomes, and
  conservative used/not-used observations.

## Scope

In: persistent project list, manual Git-backed metadata synchronization,
native-machine project ownership with cross-machine read-only viewing, graph canvas workspace, streaming markdown
assistant output, tool activity with result panels, ask-user (both
providers) and permission (Codex) interactions, on-disk persistence per
project and node, interrupt, extended-thinking surface, WebSocket
reconnect replay, Claude and Codex provider adapters, provider-neutral
project context via `CONTEXT.md`, ContextSpace bootstrap / binding /
planspace resolution / bundle snapshots, virtual-node lanes, review agents,
  programmatic verifier nodes, bundled dashboard-launched templates, and
  opt-in auto-commit op nodes with two-commit per-node diffs.

Out (for now): per-token streaming for Claude, auth, cost tracking,
model/settings pickers in the primary UI, multi-project lane
visualization, fork/worktree graph operations, and schema-generated review
forms. ContextSpace history is included in ordinary metadata sync commits.
Vendor-specific on-disk
context (`CLAUDE.md`, `.claude/settings.json`, `.claude/agents`,
`.mcp.json`) is now applied by the native `claude` binary itself when
MiniClaw2 spawns it in the project cwd.

See [`PHILOSOPHY.md`](PHILOSOPHY.md) for the design position and
[`FUTURES.md`](FUTURES.md) for the gap between it and the code.

## Run It

One-time install (Python >= 3.11, Node.js):

```bash
cd backend && pip install -e . && cd ..
cd frontend && npm install && npm run build && cd ..
```

Then a single command runs the full app. Two modes:

**Prod (default)** — FastAPI serves the built frontend and API on the
same origin:

```bash
python -m miniclaw2 --host 127.0.0.1 --port 8000 [--reload]
# UI + API: http://127.0.0.1:8000
```

`--reload` hot-reloads backend Python. Rebuild the frontend (`npm run
build` in `frontend/`) whenever you change UI code.

**Dev** — same command spawns `npm run dev` alongside the backend so
Vite's proxy routes the frontend API paths (including `/auth`, `/global-state`,
`/model-presets`, `/sessions`, `/principles`, `/skills`, `/templates`, and
`/user-templates`) plus `/ws` back to the backend port. Add `--reload` to
enable both backend auto-reload and frontend HMR; without it, neither side
reloads on source changes:

```bash
python -m miniclaw2 --dev [--reload]
# backend:             http://127.0.0.1:8000
# frontend (Vite):     http://127.0.0.1:5173  <-- visit this
```

Ctrl-C stops both processes.

**Daemon (macOS/Linux)** — a small supervisor keeps the backend (and with
`--dev`, Vite) running, restarts it if it crashes, and applies source updates
end to end:

```bash
miniclaw2 daemon start [--host H] [--port P] [--dev] [--passcode 1234]
miniclaw2 daemon status | logs [backend|vite|daemon|update] [-f] | restart | stop
miniclaw2 daemon run ...   # foreground, for launchd / systemd / tmux
```

MiniClaw2 checks the source remote in the background and announces a new
version once. Under the daemon, **更新** stops the backend, fast-forwards the
checkout, runs `pip install -e backend` / `npm ci` / `npm run build` as the
diff requires, restarts, and waits for `/health` to report the new commit;
the page reloads by itself. If the new backend fails before it migrates the
store, the daemon rolls the checkout back and restarts the old version. The
checkout must be clean with no unpushed commits. Without the daemon the
update still fast-forwards, then exits and prints the commands to run.

**Optional browser passcode** — add a four-digit passcode when the UI is
reachable by other machines:

```bash
MINICLAW_PASSCODE=1234 python -m miniclaw2 --host 0.0.0.0
# or: python -m miniclaw2 --host 0.0.0.0 --passcode 1234
```

The command-line form is visible in shell history and process listings. The
passcode creates a browser-session cookie; restarting the backend signs every
browser out. Ten consecutive failures lock new logins until the backend is
restarted. Existing logged-in sessions keep working.

This is a local/LAN access guard, not transport encryption or multi-user
authorization. Anyone who knows the passcode has the full MiniClaw2 capability,
including agent-driven code execution. Do not expose an HTTP MiniClaw2 server
directly to the public internet; put HTTPS and suitable network controls in
front of it.

## Metadata Sync

`$MINICLAW_HOME` can be synchronized through any Git remote. A persistent
project runs on any machine that has bound it to a local directory; the
creating machine is recorded only as provenance. Each machine may edit only
the nodes in its own partition. Global settings and ContextSpace files are
merged and validated in an isolated candidate tree; a structural or schema
conflict stops sync for manual resolution.

Ephemeral projects need no bound directory: after syncing to a new machine
they can keep creating nodes against a framework-managed cache outside Git,
rebuilt if the system clears it. The graph, transcripts, and published
artifacts are durable; ordinary files in the cache are not. Resuming keeps
the provenance recorded in the graph but always starts a fresh provider
session. Remote nodes stay read-only and can serve as context for new ones.

Principle files, native skill directories, `skill-imports.json` package and
dependency provenance, and node attachment selections are all part of this
metadata store and sync together. Provider/CLI credentials, macOS Keychain
entries, and other machine-local authentication state are intentionally not
included.

For an existing store and an empty remote, open **Global settings**, enter the
remote URL under **Metadata sync**, acknowledge that the private remote will
contain complete prompts, transcripts, tool output, and code, then choose
**Set up sync**. The equivalent CLI is:

```bash
python -m miniclaw2 sync init <git-url>
```

Run the same command on a fresh machine with an empty `$MINICLAW_HOME` to clone
the remote and generate a new local `machine.json`. After setup, merging and
pushing happen only when you press **Sync now** (in Global settings or the
sync center). Durable changes are committed locally in a roughly 30-second
coalescing window. A background probe reads the remote every 10 minutes
(`ls-remote`, then a fetch only if something moved) so the sync center can
show what other machines reported; it never merges or pushes, and can be
turned off per machine in Global settings.

The landing header shows what this machine still owes its remotes. Unpushed
metadata and unpushed project work (uncommitted files or commits ahead of
upstream, for projects bound on this machine) show a quiet count, and turn
into a red dot only once the oldest of them is older than a per-machine
threshold (3 days for metadata, 1 day for projects by default).

Each machine has a name, icon, and color in **Global settings → 本机 Host**;
every machine shows it under that name. Each sync also publishes a small
per-machine beacon branch (`_hosts/<machine-id>`) on the metadata remote,
which is how another machine can tell whether this one has pulled its latest
push.

Before upgrading MiniClaw2, sync once; after the upgraded process writes a
store migration, sync again. `machine.json` records a hash of the machine's
hardware identity and is not synced; hostname is only a display name. Renaming
a machine keeps its machine ID, while a store copied to different hardware
gets a new one and does not inherit the source machine's directory bindings.

A legacy identity with no recorded fingerprint whose hostname has changed is
ambiguous — the framework cannot tell a rename from a copy, and asks. Stop the
backends using the store, run one of these, and restart:

```bash
python -m miniclaw2 machine rename  # same machine, new name
python -m miniclaw2 machine copy    # a copy on different hardware
```

Both accept `--label` and need no interactive terminal. Prefer `sync init` on
a new machine over copying a store directory that contains a local identity.

Env:

- `MINICLAW_HOME` (default `~/.miniclaw2`) — root for the on-disk store.
- `MINICLAW_CONTEXT_HOME` (optional) — overrides the default
  `$MINICLAW_HOME/contextspace` ContextSpace root. Metadata sync requires this
  override to be unset or point to that default location.
- `MINICLAW_FRONTEND_DIST` (optional) — override the served frontend
  build directory. Set automatically by `python -m miniclaw2` to
  `<repo>/frontend/dist`; only export manually for non-editable
  installs.
- Claude provider: whatever auth the `claude` CLI already uses on your machine.
- TClaude provider：先安装 `tclaude` 并执行 `tclaude login`。内置的
  `tclaude-opus` 预设使用 `opus` 别名、`high` effort；具体模型由 TClaude 路由。
  普通执行、续接、Q/A、技能插件与代码审查复用 Claude 的原生流程。
  TClaude 的用户配置、hooks、快捷键和会话日志位于 `~/.tclaude`；
  Claude 使用 `CLAUDE_CONFIG_DIR`（若设置）或 `~/.claude`。
  后端启动时分别合并两者的 hooks，并保留已有配置和其他 hooks。
  `MINICLAW_TCLAUDE_BIN` 可指定可执行文件路径，默认从 `PATH` 查找 `tclaude`；
  `MINICLAW_CLAUDE_BIN` 继续独立控制 Claude。
- Antigravity provider: `agy` must be on `PATH` and logged in (`agy login`).
  The adapter speaks `agy acp` (stdio JSON-RPC): `session/new` /
  `session/resume`, `session/set_model`, one `session/prompt` per turn,
  `session/cancel` for interrupt. The selected preset's `model` is the
  full agy model id (agy encodes effort in it, e.g.
  `gemini-4-neon-high`). Ask-user runs through agy's own `ask_question`
  tool: MiniClaw2 installs a global `PreToolUse` hook in
  `~/.gemini/config/hooks.json` (only the `miniclaw2` key is rewritten)
  that asks the backend, and the user's answer is returned as the tool
  result. Skills are materialized under the run directory and passed as
  an ACP `additionalDirectories` entry. Code review is not supported, so
  an agy preset cannot be the code-review model. `MINICLAW_AGY_BIN`
  overrides the executable. Like Codex, agy has an optional host-local
  environment wrapper (Global settings → Antigravity 环境 wrapper, or
  `GET/PATCH /global-state/agy-env`): when enabled, MiniClaw2 sources the
  given script in `bash` (or `sh`) and then execs `agy acp`, so agy can
  run in an environment the backend was not started with. The setting is
  stored in `$MINICLAW_HOME/agy_env.local.json`, separate from Codex's
  `codex_env.local.json`, and never syncs; a missing script fails the
  node instead of falling back to the plain environment.
- Codex provider: `codex` must be on `PATH` and `codex doctor` should
  show working auth/config. The adapter uses
  `codex app-server --listen stdio://`, launched from the project cwd.
  The selected preset supplies `model` and reasoning effort. The model
  provider (including its `base_url`) is inherited from Codex config;
  approval and sandbox settings come from session overrides or
  `$CODEX_HOME/config.toml`, with the project cwd writable by default.

Create a Codex-backed project manually:

```bash
curl -X POST http://127.0.0.1:8000/sessions \
  -H 'content-type: application/json' \
  -d '{"cwd":"'"$PWD"'","model_preset_id":"gpt-5.6","name":"MiniClaw2"}'
```

Model selection is preset-based. Query `GET /model-presets` for the
available ids. Presets with `status: active` can be selected for new or
edited work; `status: compatibility` presets remain resolvable for old
data but cannot be newly selected. Current request bodies use
`model_preset_id` and reject the old `provider`, `model`, and
`model_provider` selection fields.

The catalog is fully configuration-driven. On first startup MiniClaw2 writes
`$MINICLAW_HOME/config.json` from the packaged starter configuration; runtime
selection then reads every preset and default from that user-owned file. There
is no separate hard-coded or protected preset catalog. The Projects page's
**Global settings** panel can:

- view the active configuration path and every configured preset;
- 添加或编辑 Codex、Claude、TClaude、Antigravity 预设；
- delete any non-default preset that is not referenced by a project;
- configure the default preset, language, concurrency, and auto-commit value
  used by new projects.

The same operations are available over REST:

```text
GET    /global-state
PATCH  /global-state/defaults
POST   /global-state/model-presets
PUT    /global-state/model-presets/{preset_id}
DELETE /global-state/model-presets/{preset_id}
```

Set another active preset as the default before deleting the current default.
Deletion also rejects presets referenced by existing project or node records,
so historical runs remain resolvable.

Opt a project into auto-commit (a `commit` op node is appended after
each agent/gate node reaches `done`, rewriting that node's
`commit_after` so the per-node diff becomes a real two-commit diff):

```bash
curl -X POST http://127.0.0.1:8000/sessions \
  -H 'content-type: application/json' \
  -d '{"cwd":"'"$PWD"'","auto_commit":true}'
```

## Feishu Remote Answers

An agent's `ask_user` question (Claude `AskUserQuestion`, Codex
`request_user_input` and the dynamic `ask_user` tool) can be pushed to Feishu
as an interactive card and answered from a phone. It is another answer
channel for the same gate: whichever of the web dialog and the card answers
first wins, and the other side shows that it was answered elsewhere.
Permission requests and human-review prose stay web-only, and questions
marked `isSecret` are never sent.

Install the optional SDK into the backend environment and restart:

```bash
pip install -e 'backend[feishu]'   # pins lark-oapi==1.7.3
```

Then open **Global settings → 远程回答** and pick **飞书**. Each machine
answers remotely through one channel (飞书, 企业微信 or none); the choice is
local (`$MINICLAW_HOME/remote_answers.local.json`) and switching keeps the
other channel's credentials:

- **扫码创建** on the first machine scans once and creates a dedicated app
  with exactly two scopes (`im:message:send_as_bot`, `im:message:readonly`)
  and the `card.action.trigger` callback over the long connection. No
  developer-console setup or version release is needed; the scanner becomes
  the bound account.
- **加入已有应用** on every other machine: paste the first machine's App ID
  and scan with the same Feishu account. The join reuses the same secret and
  binding and keeps the two scopes; the settings page lists the app's scopes
  and flags anything extra.
- **手动填写** reuses an existing app (App ID/Secret plus a pairing code sent
  to the bot in a direct message). That app also needs
  `im:message.p2p_msg:readonly` and the `im.message.receive_v1` event.

Cards are pushed only after a question has waited `delay_seconds` (default
60) without an answer. Credentials live in `$MINICLAW_HOME/feishu.local.json`
(mode 0600) and the per-host card ledger in `$MINICLAW_HOME/feishu/`; neither
is synced. Only the process that owns the store connects, so a second
backend on the same `MINICLAW_HOME` stays offline. Unbinding retires this
machine's live cards first; if Feishu cannot be reached to do so, it asks
before forgetting the credentials, because those cards would stay clickable
with nobody left to read the answers relayed onto them.

Several machines can share one app. Feishu delivers each card click to one
random connected machine, so a machine that receives a click for another
machine's card replaces the card with a receipt holding the answer; the
owner reads its pending cards back every `poll_seconds` (default 30) and
settles the receipt after checking it against its own ledger. A click that
lands on the owner settles at once, so relayed answers are the only ones
that wait for the next poll. With a single connection no polling happens;
a lone connection is rechecked every minute, so a machine that comes online
while a card is waiting starts relaying within about a minute plus one poll.
Keep the app dedicated to MiniClaw2: any other program on the same long
connection receives some of the clicks and makes them fail. The settings page
shows the live connection count to make that visible, along with a local
estimate of this machine's monthly API calls; the tenant's monthly quota is
shared with every other self-built app, and polling stops on `99991403`.

## WeCom Remote Answers

The same `ask_user` gates can go to WeCom (企业微信) instead, through an
intelligent bot on its long connection. Pick **企业微信** under **Global
settings → 远程回答**. The client is MiniClaw2's own, over `websockets`
(already installed with `uvicorn[standard]`; `pip install -e 'backend[wecom]'`
declares it explicitly).

- **扫码创建机器人** calls the undocumented scan endpoints WeCom's own CLI
  uses and creates a new bot in the scanner's company. Scanning returns only
  the bot's credentials, never the scanner, and a bot cannot message anyone
  who has not written to it, so the settings page then shows a six-digit
  pairing code: whoever sends it to the bot first becomes the bound user, and
  only that user's clicks and replies count. **手动填写** takes a Bot ID and
  Secret from a bot created by hand (API mode, long connection) and pairs the
  same way.
- **One bot per machine.** A bot holds one connection at a time; a newer one
  kicks the older. A kicked machine does not reconnect on its own (that would
  kick the other back) and shows a 重新连接 button instead. Never enter the
  same credentials on two machines.
- **One card per question.** WeCom cards have no text input, so a gate is
  sent as one markdown message with every question and option in full,
  followed by one message per question: a button card for a single-select
  question with up to five options (one tap answers it), a checkbox card for
  a multi-select question or a longer option list, and a markdown prompt for
  a question without options. Every option list ends with
  「其他（文字回答）」. The gate resolves once every question has an answer.
- **文字回答需引用题目提示。** 选择「其他（文字回答）」后，机器人会补发该题的
  Markdown 文字提示；勾选卡需先点「提交」。请引用文字提示回复，不要引用卡片：
  实测卡片引用可能只返回「该消息类型暂不能展示」，没有题号。文字提示携带
  `#K7QD-2` 一类标识，即使多题同时选择「其他」也能准确匹配。单题提问可以引用
  提问详情，多题不可以。没有引用的普通消息不会作为答案，重复点击不会重复发提示。
- **整组提问完成后发送回执。** 无论最后一题通过按钮、勾选还是文字回答，都在
  整组答案成功提交后发送一次「全部题目已回答，答案已交给 agent」通知。
- **Cards change only when clicked.** WeCom lets a card be updated only in
  the response to a click on it, within 5 s. When a question is answered on
  the web, its node ends or the machine stops, the user gets one message
  saying so, and the cards turn into closed cards the next time they are
  clicked.

Credentials live in `$MINICLAW_HOME/wecom.local.json` (mode 0600) and are
never synced or returned by any endpoint. They are as powerful as the bot
itself: the same pair can be traded for a token on WeCom's office-API
gateway, which MiniClaw2 never does. Unbinding forgets them; the bot itself
stays in WeCom until deleted there.

## Layout

```
backend/miniclaw2/
  domain.py        # Project, Node, HumanGate + state enums
  store.py         # JSON/JSONL filesystem store under $MINICLAW_HOME
  sync.py          # machine identity, local commits, explicit Git synchronization
  global_config.py # validated global defaults + configurable preset storage
  model_catalog.py # preset lookup and provider derivation from global config
  runner.py        # provider-neutral NodeRunner state machine
  providers/       # native Claude CLI (PTY+JSONL) and Codex app-server adapters
  registry.py      # ProjectRegistry orchestration over the store
  events.py        # Pydantic models for the WS protocol
  app.py           # FastAPI: REST + WebSocket gateway
  contextspace.py  # ContextSpace bindings, plugs, and bundle snapshots
  context_refresh.py # out-of-band CONTEXT.md init/refresh tasks
  git_state.py     # git helpers for commit ids and read-only diffs
  preview.py       # strict executed/virtual preview schemas
  materialize.py   # durable lane -> agent-visible graph projection
  reap.py          # validate and persist graph writes after a run
  replay.py        # versioned replay upgrades + live buffering
  workspace.py     # temporary workspace creation / cleanup
  templates/       # bundled template loader, launcher, verifier scripts
  __main__.py      # uvicorn entry

frontend/src/
  App.tsx                  # routing, WS handling, graph workspace shell
  canvas/
    Canvas.tsx             # React Flow canvas
    layout.ts              # graph materialization and layout
    nodes/                 # Agent, Op, Context, ErrorTerminal, PlanspaceLane, Root
    edges/TimelineEdge.tsx # Dependency, Timeline, Resume, Loads, OpChevron edges
  panel/
    SidePanel.tsx          # polymorphic inspector dispatch
    AgentPanel.tsx         # result/activity/pending/Inspect drawer
    ContextNodePanel.tsx   # context source inspector
    OpPanel.tsx            # commit-op transition + diff
    PlanspaceFilePanel.tsx # project CONTEXT.md viewer
    ProjectPanel.tsx       # project settings + ContextSpace activation
  components/
    ProjectsLanding.tsx    # persistent project list
    NewProjectModal.tsx    # create/select cwd + model preset
    TestsPanel.tsx         # bundled template launcher modal
    PendingGateInline.tsx  # ask-user / permission response dispatch
    ToolActivity.tsx       # provider tool result rendering
    PermissionDialog.tsx, AskUserDialog.tsx
  ws.ts                    # useSessionSocket + reconnect replay
  api.ts                   # REST helpers
  types.ts                 # mirror of backend events / models
```

On-disk layout (under `$MINICLAW_HOME`, default `~/.miniclaw2`):

```
config.json             # global defaults and complete model preset catalog
schema.json             # current shared schema contract (target set by the release)
machine.json            # local UUID + hardware fingerprint hash + label + checkpoint (not synced)
machine.lock            # inter-process lock for identity writes (not synced)
.migration-local/       # local completion receipts, maintenance lock, journal (not synced)
migration-backups/      # pre-migration file backups (not synced)
.gitignore              # excludes machine identity, backups, and temp writes
projects/<pid>/
  project.json          # includes native machine id + display label
  hosts/<machine-id>/nodes/<nid>/
    node.json           # full Node fields, rewritten on each state transition
    events.jsonl        # {schema_version, seq, event} per line, append-only
    gates.jsonl         # {action: "created"|"resolved", gate} per line

contextspace/
  contextspace.yaml
  bindings/projects/<binding-id>.yaml
  plugs/planspaces/<project-binding-slug>.<lane-slug>/
    manifest.yaml
  plugs/global/<slug>/{manifest.yaml, CONTEXT.md}
  plugs/principles/<slug>/{manifest.yaml, CONTEXT.md}
  skills/<slug>/{SKILL.md, ...}
  skill-imports.json    # import, package-membership, and auto-attach provenance
  snapshots/<bundle-id>.json
  templates/<slug>/{template.yaml,lane.yaml,prompts/}
```

Planspace IDs are project-scoped as
`planspaces.<project-binding-slug>.<lane-slug>`. The lane slug is unique only
inside its project binding, so two projects can both have an unnumbered
`direction` lane. A planspace belongs to exactly that one project binding; it
cannot be bound by another project or imported through a plug's `requires`.

The launching node's own lane is materialized in the project workspace
before a run:

```
<project_root>/.miniclaw2/graph/lanes/<planspace-id>/nodes/<nid>/
  preview.json
  transcript.json       # terminal nodes
  human-review.md       # human-interact reviews
  artifacts/            # local outputs plus published artifacts from the store
```

Files under `.miniclaw2/outputs/<nid>/` are opaque optional artifacts;
MiniClaw2 does not impose the former `output_kind`/result-file ontology or
render artifact graph nodes.

## Wire Protocol

The HTTP/WS shape is the "session"-based compat layer: each session id
is a project id, and each `user_message` spawns a fresh agent node.

List and canvas responses are projections: `GET /sessions` omits layout,
and `GET /sessions/{sid}/nodes` omits snapshot fields and truncates
`prompt`. Full node content is served per node by
`GET /sessions/{sid}/nodes/{nid}`. The projections and their fields are
defined in the route handlers.

- Project/session REST APIs:
  `GET /sessions`, `POST /sessions`, `PATCH /sessions/{sid}`,
  `PATCH /sessions/{sid}/preferences`,
  `PATCH /sessions/{sid}/layout-hints`,
  `PATCH /sessions/{sid}/planspace-view`, and
  `DELETE /sessions/{sid}`.
- Global configuration REST APIs:
  `GET /global-state`, `PATCH /global-state/defaults`, and
  `/global-state/model-presets` (`POST`, `PUT`, `DELETE`).
- ContextSpace REST APIs:
  `GET /sessions/{sid}/contextspace`,
  `PATCH /sessions/{sid}/contextspace`,
  `GET /sessions/{sid}/context-bundles`,
  `POST /sessions/{sid}/context/init`,
  `POST /sessions/{sid}/context/refresh`,
  `POST /sessions/{sid}/context/cancel`,
  `GET /sessions/{sid}/files`,
  `POST /sessions/{sid}/planspaces/blank`,
  `PATCH /sessions/{sid}/planspaces/{planspace_id}/mode`, and
  `GET /sessions/{sid}/nodes/{nid}/context-bundle`.
- Node REST APIs:
  `GET /sessions/{sid}/nodes`,
  `GET /sessions/{sid}/nodes/{nid}`,
  `GET /sessions/{sid}/nodes/{nid}/events`,
  `GET /sessions/{sid}/nodes/{nid}/diff`,
  `GET /sessions/{sid}/nodes/{nid}/preview`,
  `POST /sessions/{sid}/nodes/{nid}/rerun`, and virtual create/edit/delete/
  promote endpoints under `/sessions/{sid}/virtuals`.
- Template REST APIs:
  `GET /templates`, `GET /templates/{name}`, and
  `POST /templates/{name}/run`; user templates use `/user-templates` and
  `/sessions/{sid}/user-templates` endpoints.
- Principle REST APIs: `GET /principles`, `DELETE /principles/{slug}`.
- Agent Skill REST APIs: `GET /skills`, `POST /skills/import`, and
  `DELETE /skills/{slug}`. Import accepts a local path, zip, or Git URL; a
  multi-skill source with no explicit slug is imported as one skill package.
- Client -> server:
  `user_message {text, resume_from_node_id?, extra_principles?, extra_skills?,
  agent_op_kind?, model_preset_id?}` (the node it spawns carries no
  planspace lane; lane-scoped work is created through the REST
  endpoints above, which name their target lane explicitly),
  `interaction_response`, `interrupt`, and
  `replay_request {node_id, since_seq}`.
- Server -> client:
  `node_started` (carries `kind`, `category`, `subtype`, and agent
  `prompt`), `node_updated`,
  `text_delta`, `thinking`, `activity` (with optional `result` +
  `result_kind`), `interaction_request` (`permission`, `ask_user`,
  or `human_review_prose`), `usage`, `turn_done`,
  and `error`. Events carry monotonic `seq` values for reconnect
  replay; persisted envelopes carry an event schema version, and legacy
  records are converted during store migration rather than at runtime.

Current ask-user responses use
`response.answers.<question-id>.answers: string[]`; human reviews use
`response.prose`; permission responses use provider-neutral `allow`,
`message`, `updated_input`, `scope`, and `interrupt`. Provider adapters
translate that shape to vendor-specific decision vocabularies.

Exact shapes: [`backend/miniclaw2/events.py`](backend/miniclaw2/events.py)
and [`frontend/src/types.ts`](frontend/src/types.ts).

## Status

Store schema migrations, the support window, and the recovery commands are
documented in [`docs/schema-migrations.md`](docs/schema-migrations.md).

The code is the ledger of what has landed — this file does not enumerate
it, because such a list goes stale in a way code cannot.

For the design position, read [`PHILOSOPHY.md`](PHILOSOPHY.md). For the
gap between that position and the code — known divergences, latent
hazards that are invisible where they matter, and directions argued
through but not built — read [`FUTURES.md`](FUTURES.md).

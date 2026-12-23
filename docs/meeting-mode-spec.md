# MiniClaw2 会议模式（Meeting Mode）

> 本方案替换了旧的 Pipecat / SmallWebRTC 语音流水线，改用 OpenSkydive 的会话协议思路：**单 WebSocket + JSON 信封 + 二进制 PCM16 24 kHz 音频帧**，语音识别与合成是可插拔的 `vendor[:model]` 规格，会议大脑仍是单个 `MeetingAgent`。

## 1. 传输与协议

独立进程 `python -m miniclaw2.meeting` 默认监听 `127.0.0.1:8765`，每个客户端一条 WebSocket：

```
ws://127.0.0.1:8765/v1/session?meeting_token=<join_token>
```

（也接受 `token` 查询参数或 `Authorization: Bearer <join_token>`。）

会议是**全局的**，不绑定项目或车道：主应用在 `POST /meeting/token` 时签发
project_id 为空的全局 join token，并按需拉起这个独立进程
（`MINICLAW_MEETING_PORT` 可改端口，默认 8765；`MINICLAW_MEETING_AUTOSTART=0`
可关闭自动拉起）。会议进程通过 `HttpWorkspacePort` 带着 join token 回调主应用
的 `/meeting/projects` 与 `/sessions/{sid}/meeting/*` 路由；全局 token 可访问任意
项目的会议路由（由用户在会议中指定项目）。主应用开启访问密码时也接受这个 HMAC
token 作为这些路由的 Bearer 凭据。主应用退出时会停止自己拉起的会议子进程。
`POST /sessions/{sid}/meeting/token` 仍保留为绑定该项目的兼容入口。

- **文本帧**：JSON 信封 `{type, id, session, ts, data}`。未知字段会被拒绝（`extra="forbid"`）。
- **二进制帧**：13 字节大端头 `>BdI` = `kind:uint8, ts:float64, seq:uint32`，后面是负载：
  - `1` `screen_frame`：JPEG（客户端 → 大脑，当前会议不使用，仅接受）
  - `2` `audio_in`：PCM16LE 单声道 24 kHz（客户端 → 大脑，按住说话时持续发送）
  - `3` `voice_out`：PCM16LE 单声道 24 kHz（大脑 → 客户端，服务端 TTS 开启时发送）

连接建立后的第一条事件必须是 `session.create`，大脑回 `session.created` 和 `live.state`。

## 2. 双模态输入、双角色记录

`user` 和 `agent` 两个角色都支持「文字」与「语音」两种模态，并实时产生转写记录：

| 客户端事件 | 模态 | 行为 |
| :--- | :--- | :--- |
| `input.text.append {text, role?}` | `text` | 立即写入一条 `live.transcript`（`role` 默认 `user`）；`role=user` 时启动 agent 回合 |
| 二进制 `audio_in` 帧 + `input.audio.end {role?, utterance_id?}` | `voice` | 缓冲 PCM16；结束时**先**把录音存成一条 `status="transcribing"` 的语音记录（含已保存的 `audio` 文件名与 `duration_ms`）并发 `live.transcript`，再做静音检测、STT、`clean_transcript`；同一条记录随后更新为 `done`（带文字）或 `error`（带 `error` 原因）。`role=user` 且转写成功时启动 agent 回合；命中停止词（「停止」「stop」等）则中断当前回合 |

- `role=agent` 的文本/语音输入只产生记录，不触发 agent 再回答一轮。
- agent 回复以流式 `live.transcript`（`role=agent, modality=text, final=false`）实时更新，结束后发送 `final=true` 和 `say` 事件（客户端可用本机语音朗读，OpenSkydive 的默认做法）。
- 若配置了服务端 TTS（如 `speech.tts="openai:gpt-4o-mini-tts"`），还会把合成的 PCM 以 `kind=3 voice_out` 二进制帧下发。

- 转写失败的语音不会丢：录音与失败原因都留在记录里（`status="error"`），前端在对应气泡上显示原因并仍可回放。录音超过上限时没有可保存的音频，记录仍会留下原因。
- 被打断的 agent 回复以 `interrupted=true` 定稿保存。

所有记录同时保存在接入该会议的 `TranscriptLog` 中，可通过 `GET /meetings/{id}/records` 获取快照：

```json
{"record_id": "r_…", "role": "user", "modality": "voice", "text": "…", "final": true, "ts": 1.0, "language": "zh",
 "utterance_id": "u_…", "status": "done", "error": "", "audio": "r_….wav", "duration_ms": 1500, "interrupted": false}
```

## 2.1 会议历史与 agent 操作记录（只存本机）

每场会议在本机持久化到 `$MINICLAW_HOME/meetings/<meeting_id>/`（`meeting/history.py`）：

- `meeting.json`：元数据（开始/结束时间、状态 `live`/`ended`/`disconnected`、项目/车道、provider、模型、STT、记录/语音/转写失败/操作/改动计数，标题取第一句用户发言）
- `timeline.jsonl`：只追加的记录与操作行；同一 `record_id` / `action_id` 再次写入时，读取方以最后一行为准（语音从 transcribing 到 done/error 不需要重写文件），截断的末行会被跳过
- `audio/<record_id>.wav`：每段按住说话的录音，在转写**之前**写盘

`meetings/` 加入了同步清单的 `EXCLUDED_ROOTS` 与存储 `.gitignore`，不参与元数据同步（录音体积大且属于隐私）。会议进程负责写，主应用只读；同一场会议断线重连沿用同一个目录；会议进程启动时会把仍标为 `live` 的旧会议改为 `disconnected`。

agent 每次调用协调器工具（以及面板上的「提升执行」点击）都会生成一条操作记录，**在工具返回时立即**写入历史并广播 `meeting.action`，因此回合被打断前已经做了的改动也会留下记录：

```json
{"type": "meeting.action", "data": {"action_id": "a_…", "ts": 1.0, "tool": "create_draft", "source": "agent",
 "mutating": true, "status": "ok", "summary": "创建草稿「补测试」", "detail": "<提示词>", "node_id": "…",
 "label": "补测试", "code": "", "message": "", "project_id": "p1", "lane_id": "planspaces.…"}}
```

- `mutating=true`：建/改/删草稿、提升执行、重跑、停止、处理门控、选项目/车道。只读查询（列项目、看画布等）`mutating=false`，也会落盘，前端默认隐藏、可切换显示。
- `status`：`ok` / `pending`（需要确认、自动车道 needs_ack）/ `rejected`（如权限门控不能语音放行、提升被拒）/ `error`。
- 历史文件里还保存精简后的原始 `arguments` 与 `result`（大列表只留计数），线上事件不带这两项。

`meeting.minutes` 额外带 `actions`、`meeting_id` 与 `history`（是否已保存到本机历史）。会议结束后前端面板**原地保留**整段对话与操作卡片，不再被纪要卡片替换；面板右上角「历史」打开本机历史列表，点开某场即可只读复盘（回放录音、查看转写失败原因与操作记录，可删除）。当前不生成 AI 纪要。

## 3. 其他客户端事件与大脑事件

客户端 → 大脑：

- `lane.focus {lane_id, selected_node_ids?, viewport?}`：旧客户端兼容入口；仅在已选择项目时有效，回 `lane.context` 与 `workspace.context`（前端不再预选车道）
- `session.create {client, capabilities, stt?, model_preset_id?, effort?, language?}`：首个事件；携带初始语音模型、大脑模型 preset、思考强度与语言，服务端在建会话时一次应用，不再先起默认后端再切换
- `meeting.config_update {effort?, model_preset_id?, language?, stt?, tts?}`：热更新配置，回 `meeting.config`；切换 `model_preset_id` 会重建会议大脑后端（旧后端关闭）并广播 `live.state {provider}`
- `meeting.control {action}`：`pause_agent` / `resume_agent` / `interrupt` / `end_meeting`（结束会议会回 `meeting.minutes` 并关闭连接）

大脑 → 客户端：`session.created`、`live.state`、`workspace.context`、`live.activity`、`live.transcript`、`say`、`error`、`lane.context`、`meeting.config`、`meeting.minutes`，以及工具产生的 `draft.created`、`draft.updated`、`draft.deleted`、`promote.result`。

`workspace.context {project_id, project_name, lane_id, lane_title, lane_mode}` 表示会议当前绑定的项目和车道。会议开始时两者都为空（纯聊天）；用户在对话中说出项目和车道后，agent 通过 `list_projects` / `select_project` / `list_lanes` / `select_lane` 工具绑定，并在每次变化后广播该事件。没选项目时，涉及画布的工具统一返回 `project_required` / `lane_required`，不会猜测默认项目或车道。

## 3.1 会议大脑模型选择（预定义 provider → 模型）

会议大脑的可选模型来自全局配置 `config.json` 的 `model_presets`（唯一的
`(provider, model)` 真源），按预定义 provider 分组展示：

- `claude`（Claude Code）、`tclaude`（TClaude）、`codex`（Codex）、`agy`（Antigravity）
- 仅 `status="active"` 的 preset 可选；`compatibility` preset 不在目录中
- 每个 provider 下按配置顺序列出模型 preset（`preset_id` / `label` / `model`）

主应用 `GET /meeting/models`（以及兼容入口 `GET /sessions/{sid}/meeting/models`）
返回 `{default_model_preset_id, providers:[{provider,label,models:[...]}]}`，
`POST /meeting/token` 也会带上同一份 `models`。前端会议面板用**一级下拉**
（`meetingModelOptions` 把目录拍平，每项显示 `Provider 标签 · 模型标签`）：
模型、思考强度与语言在点击「开始会议」前的卡片里就能选好，随
`session.create {stt?, model_preset_id?, effort?, language?}` 一起下发，会议
进程启动时直接构建所选大脑后端并只准备所选语音模型；进入 live 后仍可通过
同一级下拉经 `meeting.config_update` 热切换。`build_agent_backend` 解析为
与节点执行同一套协议的会议大脑后端：`claude` / `tclaude` 走 PTY 原生
Claude Code 会话（`ClaudeNativeSession`，交互式 TUI，不是 `claude -p`），
`codex` 走 `codex app-server`（不是 `codex exec`），`agy` 走 `agy acp`；
`live.state.provider` 回报实际使用的 provider 名。Claude/TClaude 原生会话
依赖的 hook 路由由会议进程自己提供（hook 回调端口即会议进程的绑定端口），
hooks 在会议进程启动时幂等安装。`effort` 档位对所有后端通用（`agy` 的档位由
preset 的模型名承载，不额外传参）。

## 4. 语音配置（`SpeechConfig`）

- `stt`：本机模型（默认 `whisper:small`，另有 `parakeet:v3`、`canary:180m-flash`、`whisper:turbo`），
  由会议后端用 ONNX Runtime（`onnx-asr`）直接运行，不需要额外服务进程；首次开会时自动
  从 Hugging Face 按固定 revision 下载并按 SHA-256 校验到本机模型目录
  （`~/Library/Application Support/MiniClaw2/meeting-models` 或
  `$MINICLAW_MEETING_MODELS_DIR`），之后转写完全离线。模型目录与校验值复刻自
  Freefall 的本地语音（`audio/local_speech.py`）。也支持 `whisper-local`（外部
  `127.0.0.1:8178/v1` Whisper 服务）、`openai:<model>`、`fake:<text>`（测试）。
- 会中可通过 `meeting.config_update {stt}` 或 `PATCH /meetings/{id}` 切模型；
  `speech.model {spec, state, progress}` 事件报告下载/加载/就绪/错误。
- `tts`：`off`（默认，只发 `say`，前端用浏览器本机语音朗读）、`mock`（测试）、`openai:<model>`（PCM 24 kHz）
- `audio_rate`：24000；`max_talk_seconds`：单次按住说话上限（默认 120 s，超出丢弃并在 `input.audio.end` 报错）

`httpx` 只在真正调用 STT/TTS 时延迟导入；`onnx-asr` / `onnxruntime` / `numpy`
只在真正加载本机语音模型时导入，并作为 `meeting` extra 的固定版本依赖。

## 4.1 前端会议面板

侧栏第三种 mode（`panelState.mode === "meeting"`，项目页与首页顶栏的麦克风按钮都可打开）：请求全局 `POST /meeting/token` 后连接 `/v1/session`，支持文字输入（输入法组合态下的回车不会误发送）、按住说话
（采集麦克风 PCM16 24 kHz 以 `audio_in` 帧上送）、实时字幕、草稿卡片与
`draft.promote` 点击、只读显示当前项目/车道（不再提供车道下拉框）、模型/思考强度/语言/语音模型切换、本机朗读 `say`（以及服务端 TTS 时的 `voice_out` 播放）、当前项目的门控提醒和结束会议纪要。首页入口让用户不选项目也能测试纯聊天。

## 5. 安全边界（协调器强制）

与之前一致，仍由 `MeetingCoordinator` 确定性执行：AUTO 车道 `needs_ack`、promote/delete/rerun 需 `confirmed=true`、permission gate 禁止语音放行、category 默认 `regular`。agent 通过 `@@tool` 行协议直接调用 10 个工具，不再有独立执行脑。

## 6. HTTP 端点

- `GET /health`
- `GET /meetings/{id}`、`PATCH /meetings/{id}`、`GET /meetings/{id}/records`
- 主应用侧：`GET /meeting/models`（会议大脑 provider/模型目录）
- 主应用侧历史（读本机 `meetings/`）：`GET /meeting/history`（列表，新到旧）、`GET /meeting/history/{id}`（`{meeting, records, actions}`）、`GET /meeting/history/{id}/audio/{file}.wav`、`DELETE /meeting/history/{id}`
- `WS /v1/session`
- `POST /meetings/{id}/end`

主应用侧全局入口 `POST /meeting/token` 返回 `ws_url`（`/v1/session`）、`protocol: "openskydive-v1"`、`audio_rate: 24000` 与 `project_id: ""` 的全局 HMAC join token；另有 `GET /meeting/models`、`GET /meeting/speech-models` 与 `GET /meeting/projects`。`POST /sessions/{sid}/meeting/token` 保留为绑定项目的兼容入口。

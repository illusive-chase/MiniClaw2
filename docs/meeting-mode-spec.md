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
| 二进制 `audio_in` 帧 + `input.audio.end {role?}` | `voice` | 缓冲 PCM16；结束时先做静音检测（`heard_speech`），再走 STT、`clean_transcript`，写入 `live.transcript`；`role=user` 时启动 agent 回合；命中停止词（「停止」「stop」等）则中断当前回合 |

- `role=agent` 的文本/语音输入只产生记录，不触发 agent 再回答一轮。
- agent 回复以流式 `live.transcript`（`role=agent, modality=text, final=false`）实时更新，结束后发送 `final=true` 和 `say` 事件（客户端可用本机语音朗读，OpenSkydive 的默认做法）。
- 若配置了服务端 TTS（如 `speech.tts="openai:gpt-4o-mini-tts"`），还会把合成的 PCM 以 `kind=3 voice_out` 二进制帧下发。

所有记录同时保存在接入该会议的 `TranscriptLog` 中，可通过 `GET /meetings/{id}/records` 获取快照：

```json
{"record_id": "r_…", "role": "user", "modality": "voice", "text": "…", "final": true, "ts": 1.0, "language": "zh"}
```

## 3. 其他客户端事件与大脑事件

客户端 → 大脑：

- `lane.focus {lane_id, selected_node_ids?, viewport?}`：旧客户端兼容入口；仅在已选择项目时有效，回 `lane.context` 与 `workspace.context`（前端不再预选车道）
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
`POST /meeting/token` 也会带上同一份 `models`。前端会议面板提供两级下拉：
先选 provider，再选该 provider 下的模型；选择结果仍以 `model_preset_id`
经 `meeting.config_update` 下发给会议进程，由 `build_agent_backend` 解析为
Claude Code / TClaude / Codex CLI 或 `agy acp` 后端；`live.state.provider`
回报实际使用的 provider 名。`effort` 档位对所有后端通用（`agy` 的档位由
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

侧栏第三种 mode（`panelState.mode === "meeting"`，项目页与首页顶栏的麦克风按钮都可打开）：请求全局 `POST /meeting/token` 后连接 `/v1/session`，支持文字输入、按住说话
（采集麦克风 PCM16 24 kHz 以 `audio_in` 帧上送）、实时字幕、草稿卡片与
`draft.promote` 点击、只读显示当前项目/车道（不再提供车道下拉框）、模型/思考强度/语言/语音模型切换、本机朗读 `say`（以及服务端 TTS 时的 `voice_out` 播放）、当前项目的门控提醒和结束会议纪要。首页入口让用户不选项目也能测试纯聊天。

## 5. 安全边界（协调器强制）

与之前一致，仍由 `MeetingCoordinator` 确定性执行：AUTO 车道 `needs_ack`、promote/delete/rerun 需 `confirmed=true`、permission gate 禁止语音放行、category 默认 `regular`。agent 通过 `@@tool` 行协议直接调用 10 个工具，不再有独立执行脑。

## 6. HTTP 端点

- `GET /health`
- `GET /meetings/{id}`、`PATCH /meetings/{id}`、`GET /meetings/{id}/records`
- 主应用侧：`GET /meeting/models`（会议大脑 provider/模型目录）
- `WS /v1/session`
- `POST /meetings/{id}/end`

主应用侧全局入口 `POST /meeting/token` 返回 `ws_url`（`/v1/session`）、`protocol: "openskydive-v1"`、`audio_rate: 24000` 与 `project_id: ""` 的全局 HMAC join token；另有 `GET /meeting/models`、`GET /meeting/speech-models` 与 `GET /meeting/projects`。`POST /sessions/{sid}/meeting/token` 保留为绑定项目的兼容入口。

# Pipecat 实时语音会议模式（Meeting Mode）自包含设计文档与实施规范

> **文档状态**：Ready for Implementation（可直接交付下游开发 Agent 执行）
> **目标形态**：独立、自包含的 Python 实时语音与多模态会议子系统（基于 **Pipecat**），采用 **Ports & Adapters** 架构，自带内存版工作区适配器可独立运行与测试，同时预留标准接口以便后续无缝接入宿主应用（如 MiniClaw2）的后端与前端。

---

## 1. 背景与核心目标

### 1.1 业务场景

在应用内提供「会议模式（Meeting Mode）」：

- **多语种实时语音讨论**：支持 **中文（zh）、英文（en）、日语（ja）** 及三语混说（Code-Switching），支持自然打断（Barge-in）与思考停顿防误抢话。
- **边看边聊（屏幕 / 画布共享）**：支持用户共享屏幕或应用画布画面，同时同步结构化画布状态（当前项目、选中节点、视口信息），实现“指着画布讨论”。
- **多人同房演进**：架构层面原生支持从「1v1 本地 P2P」平滑升级至「多人同房 + Agent 参与讨论」（含说话人身份区分）。
- **语音驱动项目/节点操作**：根据会议讨论中的用户指令，自动**创建、修改、检查项目及项目中的节点**，并将操作进度、高亮状态、变更 Diff 与待确认请求实时同步到前端界面。

### 1.2 核心技术决策（已锁定）

| 决策项 | 锁定方案 | 说明 |
| :--- | :--- | :--- |
| **服务端语言与框架** | **Python 3.11+ / Pipecat** | 模块化 Frame Pipeline，BSD-2 开源协议，原生支持 MCP、RTVI、Smart Turn 及多传输层 |
| **双脑架构（Dual-Brain）** | **语音前端脑 + 异步执行脑** | **语音脑**：`GeminiLiveLLMService` 或 `OpenAIRealtimeLLMService`（低延迟 S2S 语音/视觉对话）；**执行脑**：`Claude` / `GPT` / `Gemini` 文本推理与工具调用模型（异步高精度读写项目节点） |
| **传输层演进路线** | **开发/MVP：P2P WebRTC** → **多人生产：SFU WebRTC** | 通过 `TransportFactory` 统一封装 `SmallWebRTCTransport`（单人零依赖）、`LiveKitTransport`（推荐自托管开源 SFU 多人房间）与 `DailyTransport` |
| **前后端控制协议** | **RTVI（Real-Time Voice Interface）** | 通过 `RTVIProcessor` + `RTVIServerMessageFrame` 实现结构化双向状态同步与前端 React/TS 对接 |

---

## 2. 总体架构设计

### 2.1 双脑实时流水线拓扑

```mermaid
flowchart TB
    subgraph Clients["客户端（1..N 名参会者）"]
        U1["参会者 A：麦克风 + 屏幕/画布轨道 + RTVI UI"]
        U2["参会者 B（多人扩展）：麦克风 + RTVI UI"]
    end

    subgraph TransportLayer["传输层抽象（TransportFactory）"]
        TR["SmallWebRTC（1v1 P2P） / LiveKit SFU（多人） / Daily"]
    end

    subgraph Pipeline["Pipecat 实时会话 Pipeline（每场会议独立实例）"]
        TIN["transport.input()"]
        VAD["SileroVAD + LocalSmartTurnAnalyzerV3（中/英/日）"]
        SPK["SpeakerIdentityProcessor（多人说话人标记）"]
        SCR["ScreenFrameThrottleProcessor（去重/限流/快照缓存）"]
        RTVI_IN["RTVIProcessor（接收画布同步/确认指令）"]
        VB["VoiceBrain：GeminiLiveLLMService / OpenAIRealtimeLLMService"]
        DBC["DualBrainCoordinator（粗粒度工具拦截 & 异步结果回注）"]
        REC["MeetingTranscriptRecorder（字幕/审计/纪要记录）"]
        TOUT["transport.output()（音频回传 + RTVIServerMessageFrame）"]
    end

    subgraph AsyncExecution["异步执行层（不阻塞语音流）"]
        TM["TaskManager（asyncio 任务池 / 取消 / 幂等）"]
        EB["ExecutionBrain（Claude / GPT / Gemini + MCP/Tools）"]
        PORT["ProjectWorkspacePort（抽象工作区接口 / MCP / 内存实现）"]
    end

    U1 <-->|"WebRTC 音视频 + DataChannel"| TR
    U2 <-->|"WebRTC 音视频 + DataChannel"| TR
    TR --> TIN --> VAD --> SPK --> SCR --> RTVI_IN --> VB --> DBC --> REC --> TOUT --> TR

    DBC -->|"1. 立即返回 accepted + 启动异步任务"| TM
    TM --> EB
    EB <-->|"CRUD / Check 项目与节点"| PORT
    EB -->|"2. 实时推送高亮/Diff/确认请求"| TOUT
    TM -->|"3. 完成后 Turn-Aware 回注摘要"| VB
```

### 2.2 为什么采用「双脑架构」而非单模型直连？

1. **解决 Claude 无原生 S2S API 问题**：Anthropic Claude 擅长复杂推理、代码/拓扑检查与精准工具调用，但无原生语音对语音实时 Socket；双脑模式让 Gemini Live / OpenAI Realtime 承担 300–500ms 级自然口语对话，让 Claude（或 GPT/Gemini 强推理版）承担后台精确执行。
2. **避免长耗时工具阻塞通话**：项目节点检查或批量修改可能耗时 3–15 秒。语音脑调用工具后立刻收到 `accepted` 回执并口头安抚用户（如“好，我已经在后台检查 `auth-flow` 的下游节点了，我们可以先继续聊下一个问题”），执行脑在后台完成后再择机播报。
3. **大幅降低语音脑 Tool Calling 幻觉率**：语音脑仅暴露 5 个高内聚、粗粒度意图工具，不直接面对几十个细粒度底层 CRUD API；所有精确 Schema 组装、依赖校验、冲突检测均交由执行脑完成。
4. **视觉与结构化双轨互补**：视频流（屏幕共享）提供直观视觉上下文，RTVI `canvas.state_sync` 提供精确的 `project_id` / `node_id` 与图拓扑，彻底规避“看画面 OCR 猜错节点 ID”的问题。

---

## 3. 推荐项目目录结构（自包含包）

下游 Agent 应在独立包目录（例如 `backend/meeting_voice/` 或独立子目录 `meeting_voice/`，由调用方按需指定根目录）下构建如下结构：

```text
meeting_voice/
├── pyproject.toml                       # 依赖与 pytest 配置
├── .env.example                         # 环境变量模板
├── docker-compose.livekit.yml           # 本地自托管 LiveKit SFU（多人模式一键启动）
├── src/
│   └── meeting_voice/
│       ├── __init__.py
│       ├── config.py                    # Pydantic v2 配置与校验
│       ├── models/
│       │   ├── session.py               # MeetingSessionState, ParticipantInfo, TaskState
│       │   ├── workspace.py             # Project, Node, NodeDiff, HealthIssue, PendingMutation
│       │   └── rtvi_events.py           # 前后端 RTVI 事件强类型 Schema
│       ├── ports/
│       │   ├── workspace_port.py        # ProjectWorkspacePort (Protocol)
│       │   ├── in_memory_workspace.py   # 内置内存工作区（带示例数据 + 乐观锁，供独立运行/测试）
│       │   └── mcp_workspace.py         # 可选 MCP 适配器（对接任意 MCP Server）
│       ├── transport/
│       │   ├── factory.py               # TransportFactory (small_webrtc | livekit | daily)
│       │   └── speaker_tracker.py       # 多人说话人追踪与身份映射
│       ├── processors/
│       │   ├── speaker_identity.py      # SpeakerIdentityProcessor
│       │   ├── screen_throttle.py       # ScreenFrameThrottleProcessor（pHash 去重 + 限流 + 快照缓存）
│       │   ├── rtvi_bridge.py           # 业务 RTVI 消息收发与状态同步处理器
│       │   ├── turn_aware_injector.py   # 等用户说完静音间隙再向 VoiceBrain 注入异步结果
│       │   └── transcript_recorder.py   # 多语种字幕、审计日志与会议纪要沉淀
│       ├── brains/
│       │   ├── prompts.py               # 语音脑（zh/en/ja）与执行脑系统提示词模板
│       │   ├── voice_brain.py           # GeminiLiveLLMService / OpenAIRealtimeLLMService 构造器
│       │   ├── execution_brain.py       # Claude / GPT / Gemini 异步推理与工具循环引擎
│       │   ├── task_manager.py          # 异步任务生命周期管理、取消、超时与进度推送
│       │   └── coordinator.py           # DualBrainCoordinator（暴露给语音脑的 5 个粗粒度工具）
│       ├── pipeline/
│       │   └── runner.py                # 组装并运行单场会议的 Pipecat PipelineTask
│       └── server/
│           ├── app.py                   # FastAPI HTTP + WebRTC Signaling + Token 签发
│           └── session_registry.py      # 多场并发会议生命周期管理
├── web_demo/                            # 极简独立测试页（用于验证音频、屏幕共享与 RTVI 联动）
│   └── index.html
└── tests/
    ├── test_workspace_port.py
    ├── test_screen_throttle.py
    ├── test_execution_brain.py
    ├── test_dual_brain_coordinator.py
    ├── test_turn_aware_injector.py
    └── test_server_api.py
```

---

## 4. 核心模块详细设计与接口契约

### 4.1 配置模型（`config.py`）

使用 `pydantic` / `pydantic-settings` 定义强类型配置：

```python
from typing import Literal
from pydantic import BaseModel, Field

VoiceBrainProvider = Literal["gemini_live", "openai_realtime"]
ExecutionBrainProvider = Literal["claude", "gpt", "gemini"]
TransportProvider = Literal["small_webrtc", "livekit", "daily"]
BargeInMode = Literal["anyone", "active_speaker_only", "disabled"]

class VoiceBrainConfig(BaseModel):
    provider: VoiceBrainProvider = "gemini_live"
    model: str = "models/gemini-2.5-flash-native-audio-preview"  # 实际部署时按环境变量覆盖最新模型 ID
    voice_id: str = "Puck"                                       # Gemini: Puck/Aoede/Kore 等; OpenAI: ash/alloy/shimmer 等
    languages: list[str] = Field(default_factory=lambda: ["zh", "en", "ja"])
    enable_local_smart_turn: bool = True                         # 使用 LocalSmartTurnAnalyzerV3 辅助语义轮次检测
    gemini_enable_context_compression: bool = True               # 强制开启以突破 15 分钟限制
    gemini_enable_session_resumption: bool = True                # 强制开启以自动恢复 ~10 分钟 WS 断连
    barge_in_mode: BargeInMode = "anyone"

class ExecutionBrainConfig(BaseModel):
    provider: ExecutionBrainProvider = "claude"
    model: str = "claude-sonnet-4-5"                             # 可切换 claude / gpt / gemini 最新强推理模型
    max_tool_steps: int = 8
    task_timeout_secs: int = 60
    require_confirm_for_destructive: bool = True                 # 删除节点/批量覆写前要求确认

class ScreenShareConfig(BaseModel):
    enabled: bool = True
    max_fps: float = 0.5                                         # 默认每 2 秒最多送 1 帧给模型，控制 Token 与带宽
    max_dimension_px: int = 1024                                 # 长边缩放上限
    jpeg_quality: int = 75
    phash_diff_threshold: int = 6                                # 感知哈希汉明距离小于阈值则视为画面静止，跳过发送
    feed_frames_to_voice_brain: bool = True                      # Gemini Live 为 True；OpenAI Realtime 自动回退为缓存快照供执行脑使用

class TransportConfig(BaseModel):
    provider: TransportProvider = "small_webrtc"
    # LiveKit 自托管/云端配置
    livekit_url: str | None = None
    livekit_api_key: str | None = None
    livekit_api_secret: str | None = None
    # Daily 配置
    daily_api_key: str | None = None
    daily_room_url: str | None = None

class MeetingConfig(BaseModel):
    meeting_id: str
    topic: str
    active_project_id: str | None = None
    voice_brain: VoiceBrainConfig = Field(default_factory=VoiceBrainConfig)
    execution_brain: ExecutionBrainConfig = Field(default_factory=ExecutionBrainConfig)
    screen_share: ScreenShareConfig = Field(default_factory=ScreenShareConfig)
    transport: TransportConfig = Field(default_factory=TransportConfig)
```

> **模型 ID 约定**：不要把模型版本号硬编码死在业务逻辑里；上述默认值必须均可通过环境变量（`VOICE_BRAIN_MODEL`、`EXECUTION_BRAIN_MODEL`）或建会 API 请求体覆盖。

---

### 4.2 工作区抽象接口（`ports/workspace_port.py`）

为了保证文档自包含且后续极易接入 MiniClaw2，所有项目/节点读写操作必须通过 `ProjectWorkspacePort` 抽象进行，**禁止**在 Pipecat 处理器或执行脑中直接写死具体数据库查询。

```python
from typing import Any, Protocol
from pydantic import BaseModel, Field

class ProjectNode(BaseModel):
    node_id: str
    project_id: str
    title: str
    node_type: str = "task"                  # 例如 task / agent / tool / milestone / note
    content: str = ""
    status: str = "draft"                    # draft / active / blocked / done
    dependencies: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    revision: int = 1                        # 乐观锁版本号

class Project(BaseModel):
    project_id: str
    name: str
    description: str = ""
    nodes: list[ProjectNode] = Field(default_factory=list)
    revision: int = 1

class HealthIssue(BaseModel):
    severity: str                            # error / warning / info
    node_id: str | None = None
    code: str                                # 例如 CYCLE_DEPENDENCY / MISSING_DEP / EMPTY_CONTENT
    message: str

class ProjectWorkspacePort(Protocol):
    async def list_projects(self) -> list[Project]: ...
    async def get_project(self, project_id: str) -> Project: ...
    async def create_project(self, name: str, description: str = "") -> Project: ...
    async def list_nodes(self, project_id: str) -> list[ProjectNode]: ...
    async def get_node(self, project_id: str, node_id: str) -> ProjectNode: ...
    async def create_node(
        self,
        project_id: str,
        title: str,
        node_type: str = "task",
        content: str = "",
        dependencies: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ProjectNode: ...
    async def update_node(
        self,
        project_id: str,
        node_id: str,
        patch: dict[str, Any],
        expected_revision: int | None = None,  # 乐观锁校验，冲突抛 RevisionConflictError
    ) -> ProjectNode: ...
    async def delete_node(
        self,
        project_id: str,
        node_id: str,
        expected_revision: int | None = None,
    ) -> dict[str, Any]: ...
    async def check_project_health(self, project_id: str) -> list[HealthIssue]: ...
```

**内置适配器要求**：
1. `InMemoryWorkspaceAdapter`：提供线程/协程安全（`asyncio.Lock`）的内存存储，实现循环依赖检测、缺失依赖检测、空内容检查与乐观锁校验，供独立运行和自动化测试使用。
2. `MCPWorkspaceAdapter`（可选扩展）：通过 Pipecat 的 `MCPClient`（`pipecat.services.mcp_service`）连接外部 MCP Server，将外部工具动态透传给 `ExecutionBrain`。

---

### 4.3 传输层、多人同房与屏幕共享（`transport/` & `processors/screen_throttle.py`）

#### （1）TransportFactory 统一抽象

- `small_webrtc`（Phase 1 默认，零基础设施依赖）：使用 Pipecat 的 `SmallWebRTCTransport` + `SmallWebRTCConnection`，通过 FastAPI `POST /api/meetings/{id}/offer` 完成 SDP Offer/Answer 交换，支持音频、视频/屏幕共享与 DataChannel。
- `livekit`（Phase 2 多人房间推荐，开源可自托管）：使用 Pipecat 的 `LiveKitTransport`（`pipecat.transports.livekit.transport`），配合 `docker-compose.livekit.yml` 运行开源 `livekit-server`，原生支持多参会者音轨分离、屏幕共享轨道与 DataChannel。
- `daily`（Phase 2 托管备选）：使用 Pipecat 的 `DailyTransport`，支持 `screenVideo` / `screenAudio` 轨道与房间事件。

> **重要要求**：不论底层选用哪一种 Transport，均需启用 `audio_in_enabled=True`、`audio_out_enabled=True`、`video_in_enabled=config.screen_share.enabled`，并将 `vad_analyzer=SileroVADAnalyzer()` 与（可选）`LocalSmartTurnAnalyzerV3` 接入轮次控制策略。

#### （2）多人同房说话人识别（`SpeakerIdentityProcessor`）

多人同房时的核心工程挑战是：**S2S 模型收到的是混合或串行音频，必须知道“当前是谁在说话”以及“谁在共享屏幕”**。

实现规范：
1. `SessionState` 维护 `participants: dict[str, ParticipantInfo]`（含 `participant_id`、`display_name`、`role`、`is_sharing_screen`、`last_spoke_at`）。
2. Transport 监听器订阅 `on_participant_joined`、`on_participant_left`、`on_screen_share_started`、`on_screen_share_stopped` 以及活跃说话人变化事件（LiveKit `active_speakers_changed` / Daily 音频轨道事件）。
3. 当活跃说话人从 A 切换为 B 时，`SpeakerIdentityProcessor`：
   - 更新 `session_state.active_speaker_id` 与 `active_speaker_name`；
   - 向语音脑注入一条轻量级、不触发回复的系统上下文消息（`LLMMessagesAppendFrame([{"role": "system", "content": f"[Speaker switched to: {name} ({role})]"}], run_llm=False)`）；
   - 将字幕事件（`transcript.delta` / `transcript.final`）与说话人信息绑定后推送给前端与会议纪要记录器。
4. 防串音与发言权策略：当 `barge_in_mode == "active_speaker_only"` 时，仅允许当前发言人或主持人触发语音脑打断；默认 `"anyone"` 允许自由插话。

#### （3）屏幕 / 画布共享双轨处理（`ScreenFrameThrottleProcessor`）

```mermaid
flowchart LR
    V["WebRTC 屏幕/画布视频帧"] --> ST["ScreenFrameThrottleProcessor"]
    ST -->|"1. 缩放 <=1024px + pHash 去重 + 限流 0.5 FPS"| CACHE["更新 SessionState.latest_visual_frame"]
    CACHE -->|"若 VoiceBrain == Gemini Live"| GL["向下游放行 InputImageRawFrame"]
    CACHE -->|"若 VoiceBrain == OpenAI Realtime"| DROP["拦截视频帧（避免不支持报错），仅保留最新快照供 ExecutionBrain 视觉分析"]
```

实现细节：
- 使用 `Pillow` 将入站图像等比缩放到长边 `<= max_dimension_px`；
- 计算感知哈希（如 `imagehash.phash` 或 8x8 dHash），与上一发送帧的汉明距离 `< phash_diff_threshold` 且未超过 15 秒强制保鲜周期时，**直接丢弃该帧**（防止静止画布消耗海量视觉 Token）；
- 始终将最新有效帧（JPEG bytes + timestamp + sharer_name）写入 `SessionState.latest_visual_frame`，以便 `ExecutionBrain` 在需要“看一下屏幕上的报错/布局”时随时取用；
- 此外，前端通过 RTVI `canvas.state_sync` 推送结构化画布状态（`active_project_id`, `selected_node_ids`, `viewport`, `recent_manual_edits`），直接写入 `SessionState.canvas_state`，并在关键变化（如用户切了选中节点）时以轻量文本注入 VoiceBrain 上下文。

---

### 4.4 语音脑（`brains/voice_brain.py`）与长会话治理

#### （1）Gemini Live 接入规范（默认推荐）

- 使用 Pipecat `GeminiLiveLLMService`（`pipecat.services.google.gemini_live`）。
- **必须配置长会话保活参数**（否则 Gemini Live 音频约 15 分钟 / 音视频约 2 分钟 / WS 约 10 分钟会断开）：
  - 开启 **Context Window Compression**（滑动窗口自动压缩历史 Token）；
  - 开启 **Session Resumption**（收到 `GoAway` 或断连时利用 resumption handle 自动无感续连，不丢失当前会议记忆）。
- 原生消费音频帧 + 限流后的屏幕/画布 `InputImageRawFrame`。

#### （2）OpenAI Realtime 接入规范（可切换）

- 使用 Pipecat `OpenAIRealtimeLLMService`（`pipecat.services.openai.realtime`）。
- 开启 `semantic_vad` 或配合 Pipecat 本地 `LocalSmartTurnAnalyzerV3`。
- **长会话监控**：记录会话累计时长与上下文条目数；当超过阈值（如 20 分钟或上下文过长）时，在对话静音间隙由 `MeetingTranscriptRecorder` 生成结构化摘要，触发平滑上下文压缩/重置并保留会议核心状态。

#### （3）语音脑 System Prompt 硬性规则（`brains/prompts.py`）

系统提示词必须包含以下约束：
1. **三语自适应**：默认跟随当前说话人的语言（中文、英文或日语）自然回复；支持技术术语中英/日英混说，不生硬翻译专有名词和节点 ID。
2. **口语化与简短**：每次口头回复控制在 1–3 句以内，禁止念出大段 Markdown 表格、JSON 或长 UUID；如需展示细节，告知用户“已在界面高亮/更新”。
3. **严格委托原则**：**绝对禁止**口头编造项目或节点状态；凡涉及查询、检查、创建、修改、删除项目或节点，必须调用注册的 5 个协调工具。
4. **异步反馈自然**：当工具返回 `{"status": "accepted"}` 时，用简短一句话确认正在后台处理，并引导讨论继续；收到后台完成回注消息时，自然总结结果（包含修改了什么或发现了什么问题）。
5. **破坏性操作确认**：当执行脑返回 `requires_confirmation: true` 时，必须口头复述影响范围并询问用户确认（或提示用户在界面点击确认）。

---

### 4.5 双脑协调器与异步执行脑（`brains/coordinator.py` & `brains/execution_brain.py`）

#### （1）暴露给语音脑的 5 个标准工具

所有工具均采用 Pipecat 的异步 `FunctionCallParams` 协议，并标记 `@tool_options(cancel_on_interruption=False, timeout_secs=30)`（防止用户中途“嗯了一声”就把后台检查任务误杀）：

| 工具名 | 参数 | 执行策略 | 返回给 VoiceBrain 的契约 |
| :--- | :--- | :--- | :--- |
| `inspect_workspace` | `intent: str`, `target_hint: str = ""`, `include_visual: bool = False` | 简单读取 ≤1.5s 尝试同步返回；复杂检查自动转后台异步任务 | 同步返回 `{status: "completed", summary, data}`；超时转异步返回 `{status: "accepted", task_id, hint}` |
| `modify_workspace` | `intent: str`, `target_hint: str = ""`, `include_visual: bool = False` | 统一提交后台 `ExecutionBrain` 异步执行（含高危操作拦截与确认机制） | 立即返回 `{status: "accepted", task_id, hint}` |
| `confirm_pending_action` | `action_id: str`, `approved: bool`, `revision_note: str = ""` | 提交或取消挂起的 `PendingMutation` | 同步返回执行结果或取消确认 |
| `get_task_status` | `task_id: str = ""` | 读取 `TaskManager` 当前运行/最近任务状态 | 同步返回任务进度列表 |
| `cancel_task` | `task_id: str` | 取消指定异步任务（若已落盘则提示不可撤回） | 同步返回取消状态 |

#### （2）Turn-Aware 异步结果回注（`processors/turn_aware_injector.py`）

**关键体验防坑**：当后台 `ExecutionBrain` 在第 8 秒完成任务时，用户可能正说到一半。如果直接把结果 `LLMMessagesAppendFrame(..., run_llm=True)` 推给 VoiceBrain，Agent 会粗暴打断正在说话的人！

实现规范：
- `TurnAwareInjector` 监听 Pipecat 的用户/机器人说话状态帧（`UserStartedSpeakingFrame` / `UserStoppedSpeakingFrame` / `BotStartedSpeakingFrame` / `BotStoppedSpeakingFrame`）；
- 当后台任务完成并投递回注事件时：
  - 若当前 **用户与 Agent 均处于静音空闲状态**（持续 ≥ 400ms）：立即向 VoiceBrain 推送 `LLMMessagesAppendFrame(..., run_llm=True)` 触发语音播报；
  - 若当前 **有人正在说话**：将回注消息暂存至优先级队列，待 `UserStoppedSpeakingFrame`（或当前轮次结束）后再合并注入，并附带时间差提示；
  - 若同一目标有更新的结果到达，旧的未播报进度通知自动合并去重，只播报最终状态。

#### （3）ExecutionBrain 多模型引擎（`brains/execution_brain.py`）

支持通过 `ExecutionBrainConfig.provider` 无缝切换三家前沿模型：

| `provider` | SDK / 客户端 | 多模态视觉支持（屏幕快照） | 工具调用方式 |
| :--- | :--- | :--- | :--- |
| `claude` | `anthropic.AsyncAnthropic` | 支持（`image` base64 content block） | Anthropic Native Tool Use |
| `gpt` | `openai.AsyncOpenAI` | 支持（`image_url` base64） | OpenAI Function Calling |
| `gemini` | `google.genai.Client`（async） | 支持（`Part.from_bytes`） | Gemini Function Calling |

**ExecutionBrain 输入上下文组装**：
1. 会议主题（`topic`）与当前对话语言（`zh` / `en` / `ja`）；
2. 最近 N 轮会议逐字稿（带说话人姓名，例如最近 15 轮）；
3. 当前结构化画布状态（`SessionState.canvas_state`：当前项目 ID、选中的节点 ID 列表）；
4. 若 `include_visual=True` 或用户指令涉及视觉指代（“这个红色的框”、“屏幕右边那个节点”），自动附带 `SessionState.latest_visual_frame`；
5. `ProjectWorkspacePort` 映射出的原子工具集（`list_projects`, `get_project`, `create_project`, `list_nodes`, `get_node`, `create_node`, `update_node`, `delete_node`, `check_project_health`）。

**高危操作确认机制（Human-in-the-Loop）**：
- 当 `require_confirm_for_destructive=True` 且 ExecutionBrain 规划了 `delete_node` 或批量修改 ≥3 个节点时：
  - 不直接落盘，而是生成 `PendingMutation(action_id, summary, diff_preview, operations)` 存入 `SessionState.pending_mutations`；
  - 立即向前端发送 RTVI `action.confirm_request`（前端可弹窗展示 Diff 并提供「确认 / 取消」按钮）；
  - 向 VoiceBrain 回注简短确认请求，用户既可**口头说“确认/取消”**（触发 `confirm_pending_action`），也可**在界面点击确认**（触发 RTVI `action.confirm_response`），两条路径共享同一个幂等状态机，防止重复执行。

---

### 4.6 前后端 RTVI 实时事件契约（`models/rtvi_events.py`）

所有结构化消息通过 Pipecat 的 `RTVIProcessor` 双向传输，服务端通过推送 `RTVIServerMessageFrame(data={...})` 主动通知所有在线客户端。

#### Server → Client（服务端推送）

| `type` | `payload` 核心字段 | 前端用途 |
| :--- | :--- | :--- |
| `meeting.state` | `status: "listening" \| "thinking" \| "speaking" \| "executing"`, `active_speaker` | 驱动语音波形、Agent 状态指示灯 |
| `transcript.final` | `speaker_id`, `speaker_name`, `role: "user" \| "assistant"`, `text`, `language`, `ts` | 实时会议字幕与记录面板 |
| `task.progress` | `task_id`, `status: "started" \| "running" \| "completed" \| "failed" \| "cancelled"`, `label`, `execution_provider` | 显示后台执行脑正在干什么（如“Claude 正在检查依赖...”） |
| `workspace.highlight` | `project_id`, `node_ids: list[str]`, `reason: str`, `ttl_ms: int` | 在画布上临时高亮 Agent 正在讨论或检查的节点 |
| `workspace.patch_applied` | `project_id`, `operation`, `entity`, `diff`, `new_revision` | 实时增量更新前端画布/项目树 |
| `action.confirm_request` | `action_id`, `summary`, `diff_preview`, `expires_at` | 弹出待确认变更卡片（支持按钮或语音确认） |
| `meeting.minutes` | `topic`, `summary`, `decisions: list[str]`, `changes_made: list[dict]`, `action_items: list[str]` | 会议结束生成结构化纪要 |

#### Client → Server（客户端发送）

| `type` | `payload` 核心字段 | 服务端行为 |
| :--- | :--- | :--- |
| `canvas.state_sync` | `active_project_id`, `selected_node_ids`, `viewport`, `client_revision` | 更新 `SessionState.canvas_state`，必要时同步给 VoiceBrain |
| `canvas.snapshot_upload` | `mime_type`, `image_base64`, `note` | 立即刷新 `SessionState.latest_visual_frame`（主动高清晰度截图） |
| `action.confirm_response` | `action_id`, `approved: bool`, `revision_note` | 触发与语音确认相同的幂等确认状态机 |
| `meeting.config_update` | `execution_provider?`, `execution_model?`, `require_confirm?`, `barge_in_mode?` | 热切换执行脑模型（如会中从 GPT 切到 Claude）或调整规则 |
| `meeting.control` | `command: "pause_agent" \| "resume_agent" \| "end_meeting"` | 暂停/恢复 Agent 发言，或结束会议触发纪要生成 |

---

### 4.7 HTTP 与信令 API 规范（`server/app.py`）

使用 FastAPI 提供会议管理与连接信令：

| Endpoint | Method | 说明 |
| :--- | :---: | :--- |
| `/health` | `GET` | 健康检查与已启用的 provider 能力探测 |
| `/api/meetings` | `POST` | 创建会议会话（接收 `MeetingConfig`），返回 `meeting_id` 与接入参数 |
| `/api/meetings/{meeting_id}/offer` | `POST` | `SmallWebRTCTransport` 的 WebRTC SDP Offer/Answer 交换（支持 ICE trickling / PATCH） |
| `/api/meetings/{meeting_id}/token` | `POST` | 为 `LiveKitTransport` / `DailyTransport` 签发指定参会者（`participant_id`, `display_name`, `role`）的房间 Token |
| `/api/meetings/{meeting_id}/status` | `GET` | 查询当前会议状态、参会者列表、运行中任务与延迟指标 |
| `/api/meetings/{meeting_id}/end` | `POST` | 优雅结束会议、停止 Pipeline、返回结构化会议纪要 `meeting.minutes` |

---

## 5. 依赖清单与环境变量

### 5.1 Python 依赖（`pyproject.toml`）

- Python 版本：`>= 3.11, < 3.14`
- 核心包：
  - `pipecat-ai[google,openai,anthropic,silero,local-smart-turn-v3,webrtc,livekit,daily,mcp]`
  - `fastapi`, `uvicorn[standard]`, `pydantic>=2.7`, `pydantic-settings`
  - `anthropic`, `openai`, `google-genai`（供 `ExecutionBrain` 直接调用）
  - `pillow`, `imagehash`, `loguru`, `httpx`
- 测试与开发包：
  - `pytest`, `pytest-asyncio`, `ruff`

### 5.2 环境变量（`.env.example`）

```dotenv
# === 语音脑（至少配置其一） ===
GOOGLE_API_KEY=                     # Gemini Live + Gemini ExecutionBrain
OPENAI_API_KEY=                     # OpenAI Realtime + GPT ExecutionBrain

# === 执行脑 ===
ANTHROPIC_API_KEY=                  # Claude ExecutionBrain
DEFAULT_VOICE_PROVIDER=gemini_live  # gemini_live | openai_realtime
DEFAULT_VOICE_MODEL=models/gemini-2.5-flash-native-audio-preview
DEFAULT_EXECUTION_PROVIDER=claude   # claude | gpt | gemini
DEFAULT_EXECUTION_MODEL=claude-sonnet-4-5

# === 传输层 ===
DEFAULT_TRANSPORT=small_webrtc      # small_webrtc | livekit | daily
LIVEKIT_URL=ws://localhost:7880
LIVEKIT_API_KEY=devkey
LIVEKIT_API_SECRET=secret
DAILY_API_KEY=

# === 运行配置 ===
HOST=0.0.0.0
PORT=8765
LOG_LEVEL=INFO
```

---

## 6. 关键工程防坑与健壮性要求

下游 Agent 在编码时必须落地以下 6 项防坑措施：

1. **工具调用不被轻度打断误杀**：注册到语音脑的后台触发工具必须配置 `@tool_options(cancel_on_interruption=False)`；真正要取消后台任务时走显式 `cancel_task` 工具或前端取消按钮。
2. **异步回注不抢话**：必须通过 `TurnAwareInjector` 监听说话状态，绝不在用户说话中途硬塞 `run_llm=True` 触发播报。
3. **乐观锁防画布并发覆盖**：用户在前端手动编辑节点与 ExecutionBrain 后台改同一节点并发发生时，`update_node` 校验 `expected_revision` 失败必须捕获 `RevisionConflictError`，由 ExecutionBrain 重新读取最新版本合并或向用户口头提示冲突。
4. **视频帧防 Token 爆炸与 OpenAI Realtime 兼容**：`ScreenFrameThrottleProcessor` 必须实现缩放 + pHash 去重 + FPS 限流；当 VoiceBrain 为 `openai_realtime` 时自动屏蔽直接下发给 VoiceBrain 的视频帧，仅写入 `latest_visual_frame` 供 ExecutionBrain 多模态分析，避免接口报错。
5. **客户端 WebRTC 音频回声消除**：`web_demo/index.html` 中调用 `navigator.mediaDevices.getUserMedia` 时必须强制开启 `echoCancellation: true, noiseSuppression: true, autoGainControl: true`，否则扬声器播放的 Agent 声音会触发无限自我打断。
6. **无外部 Key 即可跑通完整 CI 测试**：所有单元测试必须支持纯 Mock Provider（Mock VoiceBrain / Mock ExecutionBrain / `InMemoryWorkspaceAdapter`），确保在无外网、无 API Key 环境下 `pytest` 100% 通过。

---

## 7. 分阶段实施路线与验收标准（供下游 Agent 按序执行）

请下游 Agent 严格按照以下 5 个里程碑推进，每个里程碑完成后先运行对应测试验证通过再进入下一阶段：

### Milestone 1：项目骨架、数据模型与工作区层
- **交付物**：`pyproject.toml`、`.env.example`、`config.py`、`models/`、`ports/workspace_port.py`、`ports/in_memory_workspace.py`。
- **验收标准**：
  - `InMemoryWorkspaceAdapter` 完整实现项目/节点 CRUD、循环依赖与缺失依赖检查（`check_project_health`）以及乐观锁冲突异常；
  - `tests/test_workspace_port.py` 全部通过。

### Milestone 2：ExecutionBrain（Claude / GPT / Gemini）与双脑协调器
- **交付物**：`brains/execution_brain.py`、`brains/task_manager.py`、`brains/coordinator.py`、`processors/turn_aware_injector.py`、`brains/prompts.py`。
- **验收标准**：
  - 统一封装 Claude、GPT、Gemini 三种执行脑适配器（均支持多步 Tool Loop 与可选图像帧输入）；
  - 实现“快路径同步 / 慢路径异步 `accepted` 回执 + 后台完成后 Turn-Aware 回注”；
  - 实现高危操作 `PendingMutation` 确认流（语音确认与 RTVI 按钮确认幂等互斥）；
  - `tests/test_execution_brain.py`、`tests/test_dual_brain_coordinator.py`、`tests/test_turn_aware_injector.py` 全部通过。

### Milestone 3：Pipecat 实时 Pipeline、屏幕共享节流与 RTVI 桥接
- **交付物**：`brains/voice_brain.py`、`processors/screen_throttle.py`、`processors/rtvi_bridge.py`、`processors/transcript_recorder.py`、`pipeline/runner.py`。
- **验收标准**：
  - 支持 `gemini_live`（开启上下文压缩与会话恢复配置）与 `openai_realtime` 双语音脑构造；
  - `ScreenFrameThrottleProcessor` 通过静止帧去重、FPS 限流、长边缩放及 OpenAI 模式降级快照缓存测试（`tests/test_screen_throttle.py`）；
  - `RTVIProcessor` 正确处理 `canvas.state_sync`、`action.confirm_response`、`meeting.config_update`，并向下游发出 `RTVIServerMessageFrame`。

### Milestone 4：TransportFactory（P2P + 多人 LiveKit/Daily）、说话人追踪与 FastAPI 服务
- **交付物**：`transport/factory.py`、`transport/speaker_tracker.py`、`processors/speaker_identity.py`、`server/session_registry.py`、`server/app.py`、`docker-compose.livekit.yml`、`web_demo/index.html`。
- **验收标准**：
  - `SmallWebRTCTransport` 可通过 `web_demo/index.html` 在本地一键建立语音 + 屏幕共享 + RTVI 数据通道；
  - `LiveKitTransport` 与 `DailyTransport` 工厂路径和 Token 签发接口完整实现，`SpeakerIdentityProcessor` 正确响应参会者加入/离开与说话人切换事件；
  - `tests/test_server_api.py` 覆盖建会、状态查询、配置热切换与结束生成纪要接口并全部通过。

### Milestone 5：端到端验证与交付检查
- **交付物**：`README.md`（启动指南、P2P 本地运行命令、LiveKit 多人模式启动命令、宿主应用接入 `ProjectWorkspacePort` 说明）。
- **验收标准**：
  - 静态检查 `ruff check` 零错误；
  - 全量 `pytest` 在无外网/无 API Key 环境下 100% 通过；
  - 提供独立冒烟测试脚本（配好真实 Key 后可手工验证中/英/日三语对话、思考停顿不抢话、边共享屏幕边查改节点、后台任务执行不冷场）。

---

## 8. 宿主系统集成预留说明（供后续接入 MiniClaw2 参考）

本子系统与宿主应用的解耦边界仅有 3 处，未来接入时无需重写任何 Pipecat Pipeline 代码：

1. **后端业务数据对接**：实现一个 `MiniClawWorkspaceAdapter(ProjectWorkspacePort)` 替换 `InMemoryWorkspaceAdapter`（或直接通过 `MCPWorkspaceAdapter` 复用现有 MCP 工具）。
2. **前端 UI 联动对接**：在宿主前端引入 `@pipecat-ai/client-js` / `@pipecat-ai/client-react`（配 `@pipecat-ai/small-webrtc-transport` 或 `@pipecat-ai/livekit-transport`），订阅第 4.6 节定义的 7 个 `Server → Client` 事件，并在画布交互时发送 `canvas.state_sync` 与 `action.confirm_response`。
3. **鉴权与租户隔离**：在 `server/app.py` 的 FastAPI 路由层挂载宿主应用的 Auth Dependency，将 `user_id` / `tenant_id` 透传至 `ProjectWorkspacePort` 工厂即可。

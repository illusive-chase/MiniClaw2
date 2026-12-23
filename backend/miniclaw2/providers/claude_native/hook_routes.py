"""HTTP endpoints the installed Claude Code hooks call back into.

Extracted from ``app.py`` so both the main MiniClaw2 app and the standalone
meeting process can serve the same hook contract: whichever process owns the
``ClaudeNativeSession`` that spawned a PTY must also own these routes, because
``hook_runtime`` state (ask dispatchers, turn-complete slots, subagent
ledgers) is process-local.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from . import hook_runtime

logger = logging.getLogger(__name__)


def require_hook_token(request: Request) -> None:
    auth = request.headers.get("Authorization", "")
    expected = f"Bearer {hook_runtime.token()}"
    if auth != expected:
        raise HTTPException(status_code=403, detail="invalid hook token")


def pending_subagent_reason(pending: list[str]) -> str:
    """The instruction Claude receives when its turn is held open."""
    listed = "、".join(pending) if pending else "未知"
    return (
        f"本轮还有 {len(pending)} 个子代理在运行（{listed}），现在不能结束轮次。"
        "子代理的结果通过通知异步返回；如果轮次在此结束，节点会被回收，"
        "它们的工作会全部丢失，且其完成通知可能污染后续轮次的会话分支。\n\n"
        "请等待它们的完成通知到达，收下结果后再写 preview 收场。"
        "如果确认某个子代理不会返回，用 TaskStop 终止它，"
        "然后在 preview 里说明哪部分工作没有覆盖。"
        "不要重新派发子代理——在本环境下 Agent 工具恒为异步，"
        "需要并行调查时请自己直接调用 Read/Grep/Bash。"
    )


def install_hook_routes(app: FastAPI) -> None:
    @app.post("/hook/ask")
    async def hook_ask(request: Request) -> JSONResponse:
        require_hook_token(request)
        body = await request.json()
        node_id = body.get("node_id")
        payload = body.get("payload")
        if not isinstance(node_id, str) or not isinstance(payload, dict):
            raise HTTPException(400, "invalid hook payload")
        dispatcher = hook_runtime.get_ask_dispatcher(node_id)
        if dispatcher is None:
            raise HTTPException(404, f"no active session for node {node_id!r}")
        try:
            directive = await dispatcher(payload)
        except Exception as exc:  # noqa: BLE001
            logger.exception("hook_ask dispatcher failed")
            raise HTTPException(500, f"ask dispatch failed: {exc}") from exc
        return JSONResponse(content=directive)

    @app.post("/hook/session-ready")
    async def hook_session_ready(request: Request) -> JSONResponse:
        require_hook_token(request)
        body = await request.json()
        session_id = body.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise HTTPException(400, "session_id required")
        hook_runtime.signal_session_ready(session_id)
        return JSONResponse({"ok": True})

    @app.post("/hook/turn-complete")
    async def hook_turn_complete(request: Request) -> JSONResponse:
        require_hook_token(request)
        body = await request.json()
        node_id = body.get("node_id")
        if not isinstance(node_id, str) or not node_id:
            raise HTTPException(400, "node_id required")
        # node_id is inherited by every descendant of the PTY child, so it
        # names the node but proves nothing. The session id comes from the
        # Stop payload of the process that is actually stopping; without a
        # match the signal is dropped rather than trusted.
        session_id = body.get("session_id")
        owned_session = (
            session_id if isinstance(session_id, str) and session_id else None
        )

        if owned_session is not None and hook_runtime.is_owned_session(
            node_id, owned_session
        ):
            raw_running = body.get("running_agent_ids")
            hook_runtime.reconcile_subagents(
                node_id,
                [item for item in raw_running if isinstance(item, str) and item]
                if isinstance(raw_running, list)
                else None,
            )
            if hook_runtime.should_block_stop(node_id):
                pending = hook_runtime.running_subagents(node_id)
                logger.info(
                    "refusing turn end for node %s: %d subagent(s) still running",
                    node_id,
                    len(pending),
                )
                return JSONResponse(
                    {
                        "decision": "block",
                        "reason": pending_subagent_reason(pending),
                    }
                )
            if hook_runtime.has_running_subagents(node_id):
                pending = hook_runtime.running_subagents(node_id)
                logger.warning(
                    "node %s is ending its turn with %d subagent(s) still "
                    "running; their results are lost",
                    node_id,
                    len(pending),
                )
                hook_runtime.note_abandoned_subagents(
                    node_id,
                    f"本轮结束时仍有 {len(pending)} 个子代理未结束"
                    f"（{', '.join(pending)}），其结果已丢失。",
                )

        accepted = hook_runtime.signal_turn_complete(node_id, owned_session)
        if not accepted:
            logger.warning(
                "refused turn-complete for node %s from unowned session %r",
                node_id,
                session_id,
            )
        return JSONResponse({"ok": True, "accepted": accepted})

    @app.post("/hook/subagent")
    async def hook_subagent(request: Request) -> JSONResponse:
        require_hook_token(request)
        body = await request.json()
        node_id = body.get("node_id")
        agent_id = body.get("agent_id")
        phase = body.get("phase")
        if not isinstance(node_id, str) or not node_id:
            raise HTTPException(400, "node_id required")
        if not isinstance(agent_id, str) or not agent_id:
            raise HTTPException(400, "agent_id required")
        if phase not in ("start", "stop"):
            raise HTTPException(400, "phase must be 'start' or 'stop'")
        agent_type = body.get("agent_type")

        session_id = body.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            logger.warning(
                "ignoring subagent %s for node %s: no session id",
                phase,
                node_id,
            )
            return JSONResponse({"ok": True, "accepted": False})
        if not hook_runtime.is_owned_session(node_id, session_id):
            logger.info(
                "ignoring subagent %s for node %s from unowned session %r",
                phase,
                node_id,
                session_id,
            )
            return JSONResponse({"ok": True, "accepted": False})

        if phase == "start":
            hook_runtime.record_subagent_start(
                node_id,
                agent_id,
                agent_type if isinstance(agent_type, str) else "",
            )
        else:
            raw_running = body.get("running_agent_ids")
            running = (
                [item for item in raw_running if isinstance(item, str) and item]
                if isinstance(raw_running, list)
                else None
            )
            hook_runtime.record_subagent_stop(node_id, agent_id, running)
        return JSONResponse({"ok": True, "accepted": True})


__all__ = ["install_hook_routes", "pending_subagent_reason", "require_hook_token"]

"""Stage API for a browser-owned game, separate from dialogue and Director sessions."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any
from weakref import WeakKeyDictionary

from fastapi import APIRouter, HTTPException
from openai import APIConnectionError, APITimeoutError, APIStatusError

from ..director.models import SceneEvent
from ..director.service import DirectorService, StageReplyError
from ..director.session import SceneSession
from ..llm_usage import DeepSeekUsageTracker
from ..stage.letters import StageLetterRequest, write_letter
from ..stage.models import (
    ACTION_TYPES,
    CreateStageSessionRequest,
    RecoverStageSessionRequest,
    StageTurnRequest,
)
from ..stage.service import StageSceneService
from ..stage.turns import PENDING_LIMIT, REPLAY_LIMIT, StageConflict, TurnLedger
from .identity import Owner, check_owner
from .sessions import SceneSessions, live_scene


def _translate_exception(exc: Exception) -> HTTPException:
    if isinstance(exc, StageReplyError):
        return HTTPException(status_code=502, detail="角色回复解析失败，本轮未保存，请重试。")
    if isinstance(exc, APITimeoutError):
        return HTTPException(status_code=504, detail="舞台导演上游模型请求超时")
    if isinstance(exc, APIConnectionError):
        return HTTPException(status_code=502, detail="无法连接舞台导演上游模型")
    if isinstance(exc, APIStatusError):
        return HTTPException(
            status_code=502,
            detail=f"舞台导演上游模型返回错误: {exc.status_code}",
        )
    return HTTPException(status_code=500, detail="舞台导演执行失败")


def create_stage_router(
    *,
    director_service: DirectorService,
    stage_service: StageSceneService,
    sessions: SceneSessions,
    session_ttl_seconds: int,
    max_stage_actions: int,
    usage_tracker: DeepSeekUsageTracker | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/stage", tags=["stage"])
    # Reuse the registry's expiry policy. No reference from a ledger back to its session.
    ledgers: WeakKeyDictionary[SceneSession, TurnLedger] = WeakKeyDictionary()

    def lookup(owner: str, session_id: str) -> SceneSession:
        session = live_scene(sessions, owner, session_id, session_ttl_seconds)
        if session is None:
            raise HTTPException(status_code=404, detail="舞台会话不存在")
        return session

    def snapshot(session: SceneSession) -> dict[str, Any]:
        ledger = ledgers[session]
        return {
            "schema_version": "agent_stage_session.v1",
            **session.public_snapshot(),
            "world_revision": ledger.revision,
            "pending_actions": [entry.action for entry in ledger.pending.values()],
        }

    @router.get("/capabilities")
    async def stage_capabilities() -> dict[str, Any]:
        return {
            "schema_version": "agent_stage_api.v1",
            "session_api": 1,
            "turn_schema_version": "agent_stage_turn.v1",
            "live_stage_schema_version": "live_stage.v1",
            "max_stage_actions_per_turn": max(0, max_stage_actions),
            "action_types": list(ACTION_TYPES),
            "player_character": 1,
            "client_turn_id": 1,
            "world_revision": 1,
            "allowed_actions": 1,
            "action_results": 1,
            "activity_invites": 1,
            "invitation_planner": 1,
            "session_recovery": 1,
            "letter_reply": 1,
            "replay_window": REPLAY_LIMIT,
            "pending_action_limit": PENDING_LIMIT,
        }

    async def start(
        request: CreateStageSessionRequest, owner: str,
    ) -> dict[str, Any]:
        check_owner(owner, request.user_uuid)
        try:
            session = await stage_service.create_session(owner, request)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if isinstance(request, RecoverStageSessionRequest):
            session.append_event(SceneEvent(
                event_type="scene_event",
                actor=director_service._narrator_actor(),
                content="游戏已确认的前情：" + request.confirmed_context.strip(),
            ))
        ledgers[session] = TurnLedger()
        sessions[owner, session.session_id] = session
        return snapshot(session)

    @router.post("/sessions")
    async def create_session(request: CreateStageSessionRequest, owner: Owner) -> dict[str, Any]:
        return await start(request, owner)

    @router.post("/sessions/recover")
    async def recover_session(request: RecoverStageSessionRequest, owner: Owner) -> dict[str, Any]:
        """Start a new session from a short summary of facts saved by this player."""
        return await start(request, owner)

    @router.get("/sessions/{session_id}")
    async def get_session(session_id: str, owner: Owner) -> dict[str, Any]:
        return snapshot(lookup(owner, session_id))

    @router.post("/letter")
    async def stage_letter(request: StageLetterRequest, owner: Owner) -> dict[str, str]:
        scope = (
            usage_tracker.operation(user_uuid=owner, feature="stage_letter")
            if usage_tracker is not None else nullcontext()
        )
        try:
            with scope:
                return {"text": await write_letter(director_service, request)}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="未找到收信人") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="信件格式无效") from exc
        except Exception as exc:
            raise _translate_exception(exc) from exc

    @router.post("/turn")
    async def stage_turn(request: StageTurnRequest, owner: Owner) -> dict[str, Any]:
        check_owner(owner, request.user_uuid)
        if request.generate_voice:
            raise HTTPException(
                status_code=400,
                detail="舞台 API 当前只返回文本，请使用现有语音接口生成语音",
            )
        session = lookup(owner, request.session_id)
        scope = (
            usage_tracker.operation(user_uuid=owner, feature="stage_turn")
            if usage_tracker is not None else nullcontext()
        )
        try:
            with scope:
                return await ledgers[session].turn(session, stage_service, request)
        except StageConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise _translate_exception(exc) from exc

    return router

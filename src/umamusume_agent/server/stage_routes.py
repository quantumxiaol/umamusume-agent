"""Additive Stage API; existing dialogue and Director routes remain unchanged."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from openai import APIConnectionError, APITimeoutError, APIStatusError

from ..director.service import DirectorService
from ..llm_usage import DeepSeekUsageTracker
from ..stage.models import CreateStageSessionRequest, StageTurnRequest
from ..stage.service import StageSceneService
from .identity import Owner, check_owner
from .sessions import SceneSessions, live_scene


def _translate_exception(exc: Exception) -> HTTPException:
    if isinstance(exc, APITimeoutError):
        return HTTPException(status_code=504, detail="舞台导演上游模型请求超时")
    if isinstance(exc, APIConnectionError):
        return HTTPException(status_code=502, detail="无法连接舞台导演上游模型")
    if isinstance(exc, APIStatusError):
        return HTTPException(
            status_code=502,
            detail=f"舞台导演上游模型返回错误: {exc.status_code}",
        )
    return HTTPException(status_code=500, detail=f"舞台导演执行失败: {exc}")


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

    @router.get("/capabilities")
    async def stage_capabilities() -> dict[str, Any]:
        return {
            "schema_version": "agent_stage_api.v1",
            "session_api": 1,
            "turn_schema_version": "agent_stage_turn.v1",
            "live_stage_schema_version": "live_stage.v1",
            "max_stage_actions_per_turn": max(0, max_stage_actions),
            "action_types": [
                "actor.move_to",
                "actor.travel_to_scene",
                "actor.approach",
                "actor.follow",
                "actor.stop_follow",
                "actor.face",
                "actor.face_actor",
                "actor.stop",
                "dialogue.say",
            ],
        }

    @router.post("/sessions")
    async def create_session(
        request: CreateStageSessionRequest,
        owner: Owner,
    ) -> dict[str, Any]:
        check_owner(owner, request.user_uuid)
        try:
            session = await director_service.create_session(
                user_uuid=owner,
                template_id=request.template_id,
                custom_scene=request.custom_scene,
                character_names=request.character_names,
                story_outline=request.story_outline,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sessions[owner, session.session_id] = session
        return {
            "schema_version": "agent_stage_session.v1",
            **session.public_snapshot(),
        }

    @router.post("/turn")
    async def stage_turn(request: StageTurnRequest, owner: Owner) -> dict[str, Any]:
        if request.generate_voice:
            raise HTTPException(
                status_code=400,
                detail="舞台 API 当前只返回文本；请使用现有语音接口生成语音",
            )
        check_owner(owner, request.user_uuid)
        session = live_scene(sessions, owner, request.session_id, session_ttl_seconds)
        if session is None:
            raise HTTPException(status_code=404, detail="舞台会话不存在")
        try:
            if usage_tracker is None:
                result = await stage_service.execute_turn(
                    session,
                    request.events,
                    live_stage=request.live_stage,
                    actor_bindings=request.actor_bindings,
                )
            else:
                with usage_tracker.operation(
                    user_uuid=session.user_uuid,
                    feature="stage_turn",
                ):
                    result = await stage_service.execute_turn(
                        session,
                        request.events,
                        live_stage=request.live_stage,
                        actor_bindings=request.actor_bindings,
                    )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise _translate_exception(exc) from exc
        return {
            "schema_version": "agent_stage_turn.v1",
            "session_id": session.session_id,
            "turn_index": session.turn_index,
            "events": [event.model_dump(mode="json") for event in result.events],
            "stage_actions": [
                action.model_dump(mode="json", exclude_none=True)
                for action in result.actions
            ],
            "scene_state": session.timeline.state.model_dump(mode="json"),
        }

    return router

"""FastAPI routes for the isolated director-mode scene service."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import nullcontext
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from openai import APIConnectionError, APITimeoutError, APIStatusError
from pydantic import BaseModel, model_validator

from ..dialogue.models import DialogueInputEvent
from ..director.models import CustomSceneDefinition, SceneRecoverySnapshot
from ..director.service import DirectorService
from ..director.session import SceneSession
from ..director.memory import memory_payload
from ..llm_usage import DeepSeekUsageTracker
from ..input_limits import validate_input_batch
from ..tts.models import tts_context_start
from .dialogue_turns import progress_events
from .identity import Owner, check_owner
from .sessions import SceneSessions, live_scene

logger = logging.getLogger(__name__)


class CreateDirectorSessionRequest(BaseModel):
    template_id: str | None = None
    custom_scene: CustomSceneDefinition | None = None
    story_outline: str = ""
    character_names: list[str]
    user_uuid: str | None = None


class DirectorTurnRequest(BaseModel):
    session_id: str
    user_uuid: str
    events: list[DialogueInputEvent]
    generate_voice: bool = False

    @model_validator(mode="after")
    def check_input_size(self):
        validate_input_batch([event.content for event in self.events])
        return self


class DirectorHistoryRequest(BaseModel):
    user_uuid: str


class DirectorRecoveryRequest(BaseModel):
    user_uuid: str
    snapshot: SceneRecoverySnapshot


class DirectorRegenerateRequest(BaseModel):
    user_uuid: str
    generate_voice: bool = False


def _translate_exception(exc: Exception) -> HTTPException:
    if isinstance(exc, APITimeoutError):
        return HTTPException(status_code=504, detail="导演模式上游模型请求超时")
    if isinstance(exc, APIConnectionError):
        return HTTPException(status_code=502, detail="无法连接导演模式上游模型")
    if isinstance(exc, APIStatusError):
        return HTTPException(
            status_code=502,
            detail=f"导演模式上游模型返回错误: {exc.status_code}",
        )
    return HTTPException(status_code=500, detail=f"导演模式执行失败: {exc}")


def create_director_router(
    *,
    service: DirectorService,
    sessions: SceneSessions,
    session_ttl_seconds: int,
    voice_service: Any | None = None,
    enable_tts: bool = False,
    usage_tracker: DeepSeekUsageTracker | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/director", tags=["director"])
    ttl_seconds = max(0, session_ttl_seconds)

    def get_session(session_id: str, user_uuid: str) -> SceneSession:
        session = live_scene(sessions, user_uuid, session_id, ttl_seconds)
        if session is None:
            raise HTTPException(status_code=404, detail="导演场景会话不存在")
        return session

    def tts_context_events(
        session: SceneSession,
        *,
        before_sequence: int,
    ) -> list[dict[str, Any]]:
        end = before_sequence - 1  # SceneTimeline numbers events from one.
        return [
            {
                "event_id": event.event_id,
                "actor_id": event.actor.actor_id if event.actor else "",
                "actor_type": (
                    event.actor.actor_type if event.actor else "narrator"
                ),
                "display_name": (
                    event.actor.display_name if event.actor else "环境"
                ),
                "event_type": event.event_type,
                "content": event.content,
                "action": event.action,
                "dialogue": event.dialogue,
            }
            for event in session.timeline.events[tts_context_start(end):end]
            if not event.hidden and event.visible_to == "all"
        ]

    def tts_cast(session: SceneSession) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for participant in session.participants:
            actor = participant.actor
            character = session.characters.get(actor.actor_id)
            items.append(
                {
                    "actor_id": actor.actor_id,
                    "name_zh": actor.display_name,
                    "name_jp": (
                        character.name_jp
                        if character is not None
                        else (
                            "トレーナー"
                            if actor.actor_type == "trainer"
                            else actor.display_name
                        )
                    ),
                    "actor_type": actor.actor_type,
                }
            )
        return items

    async def submit_event_voice(
        session: SceneSession,
        event: Any,
    ) -> dict[str, Any] | None:
        if (
            not enable_tts
            or voice_service is None
            or event.event_type != "character_reply"
            or event.actor is None
            or not event.dialogue
            or event.source_format == "parse_error"
        ):
            return None
        character = session.characters.get(event.actor.actor_id)
        if character is None:
            return None
        return await voice_service.submit_dialogue(
            user_uuid=session.user_uuid,
            source_session_id=session.session_id,
            utterance_id=f"{event.event_id}:r{event.revision}",
            character=character,
            dialogue_text=event.dialogue,
            actor_id=event.actor.actor_id,
            target_actor_ids=event.target_actor_ids,
            cast=tts_cast(session),
            context_events=tts_context_events(
                session,
                before_sequence=event.sequence,
            ),
        )

    @router.get("/templates")
    async def list_templates() -> dict[str, Any]:
        return {
            "templates": [
                template.model_dump(mode="json")
                for template in service.template_repository.list()
            ]
        }

    @router.get("/history")
    async def list_director_history(
        owner: Owner,
        limit: int = 50,
    ) -> dict[str, Any]:
        return {
            "scenes": service.list_history(
                user_uuid=owner,
                limit=min(100, max(1, limit)),
            )
        }

    @router.post("/history/{session_id}/resume")
    async def resume_director_history(
        session_id: str,
        request: DirectorHistoryRequest,
        owner: Owner,
    ) -> dict[str, Any]:
        check_owner(owner, request.user_uuid)
        live_session = live_scene(sessions, owner, session_id, ttl_seconds)
        if live_session is not None:
            return live_session.public_snapshot()
        try:
            session = await service.restore_session(
                user_uuid=owner,
                session_id=session_id,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        session.touch()
        sessions[owner, session.session_id] = session
        return session.public_snapshot()

    @router.get('/history/{session_id}/restored')
    async def read_restored_scene(session_id: str, owner: Owner) -> dict[str, Any]:
        try:
            scene = await service.restore_session(user_uuid=owner, session_id=session_id, restored_only=True)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail='升级前的场景副本不存在') from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return scene.public_snapshot()

    @router.delete("/history/{session_id}")
    async def delete_director_history(
        session_id: str,
        owner: Owner,
    ) -> dict[str, Any]:
        try:
            service.delete_history(
                user_uuid=owner,
                session_id=session_id,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sessions.pop((owner, session_id), None)
        return {"status": "deleted", "session_id": session_id}

    @router.post("/sessions")
    async def create_session(
        request: CreateDirectorSessionRequest,
        owner: Owner,
    ) -> dict[str, Any]:
        check_owner(owner, request.user_uuid)
        try:
            session = await service.create_session(
                user_uuid=owner,
                template_id=request.template_id,
                character_names=request.character_names,
                custom_scene=request.custom_scene,
                story_outline=request.story_outline,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sessions[owner, session.session_id] = session
        return session.public_snapshot()

    @router.post("/sessions/recover")
    async def recover_scene_session(
        request: DirectorRecoveryRequest,
        owner: Owner,
    ) -> dict[str, Any]:
        check_owner(owner, request.user_uuid)
        check_owner(owner, request.snapshot.user_uuid)
        live_session = live_scene(sessions, owner, request.snapshot.session_id, ttl_seconds)
        if live_session is not None:
            return live_session.public_snapshot()
        try:
            # Another tab or an administrator may already have restored a newer
            # copy between the browser's history lookup and its recovery POST.
            try:
                session = await service.restore_session(user_uuid=owner, session_id=request.snapshot.session_id)
            except FileNotFoundError:
                session = await service.recover_browser_snapshot(user_uuid=owner, snapshot=request.snapshot)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sessions[owner, session.session_id] = session
        return session.public_snapshot()

    @router.get("/sessions/{session_id}")
    async def get_scene_session(
        session_id: str,
        owner: Owner,
    ) -> dict[str, Any]:
        return get_session(session_id, owner).public_snapshot()

    @router.delete("/sessions/{session_id}")
    async def delete_scene_session(
        session_id: str,
        owner: Owner,
    ) -> dict[str, Any]:
        session = get_session(session_id, owner)
        sessions.pop((owner, session.session_id))
        return {"status": "deleted", "session_id": session_id}

    @router.post("/turn")
    async def director_turn(request: DirectorTurnRequest, owner: Owner) -> dict[str, Any]:
        session = get_session(request.session_id, check_owner(owner, request.user_uuid))
        try:
            if usage_tracker is None:
                events = await service.execute_turn(session, request.events)
            else:
                with usage_tracker.operation(
                    user_uuid=session.user_uuid,
                    feature="director_turn",
                ):
                    events = await service.execute_turn(session, request.events)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise _translate_exception(exc) from exc
        event_payloads: list[dict[str, Any]] = []
        for event in events:
            event_payload = event.model_dump(mode="json")
            if request.generate_voice:
                voice = await submit_event_voice(session, event)
                if voice:
                    event_payload["voice"] = voice
            event_payloads.append(event_payload)

        return {
            "session_id": session.session_id,
            "turn_index": session.turn_index,
            "events": event_payloads,
            "scene_state": session.timeline.state.model_dump(mode="json"),
            **memory_payload(session),
        }

    @router.post(
        "/sessions/{session_id}/events/{event_id}/regenerate"
    )
    async def regenerate_director_reply(
        session_id: str,
        event_id: str,
        request: DirectorRegenerateRequest,
        owner: Owner,
    ) -> dict[str, Any]:
        session = get_session(session_id, check_owner(owner, request.user_uuid))
        try:
            if usage_tracker is None:
                event = await service.regenerate_reply(
                    session,
                    event_id=event_id,
                )
            else:
                with usage_tracker.operation(
                    user_uuid=session.user_uuid,
                    feature="director_regenerate",
                ):
                    event = await service.regenerate_reply(
                        session,
                        event_id=event_id,
                    )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise _translate_exception(exc) from exc
        payload = event.model_dump(mode="json")
        if request.generate_voice:
            voice = await submit_event_voice(session, event)
            if voice:
                payload["voice"] = voice
        return {
            "session_id": session.session_id,
            "event": payload,
            "scene_state": session.timeline.state.model_dump(mode="json"),
        }

    @router.post("/turn_stream")
    async def director_turn_stream(
        request: DirectorTurnRequest,
        owner: Owner,
    ) -> StreamingResponse:
        session = get_session(request.session_id, check_owner(owner, request.user_uuid))

        async def event_generator():
            try:
                operation = (
                    usage_tracker.operation(
                        user_uuid=session.user_uuid,
                        feature="director_turn",
                    )
                    if usage_tracker is not None
                    else nullcontext()
                )
                async def run(notify):
                    with operation:
                        async for event in service.stream_turn(session, request.events, on_progress=notify):
                            await notify({"scene_event": event})

                async for kind, data in progress_events(run):
                    if kind == "heartbeat":
                        yield ": keepalive\n\n"
                    elif kind == "context_status" and "scene_event" not in data:
                        yield f"event: context_status\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                    elif kind == "context_status":
                        event = data["scene_event"]
                        event_name = (
                            "character_reply"
                            if event.event_type == "character_reply"
                            else "scene_event"
                        )
                        event_payload = event.model_dump(mode="json")
                        if request.generate_voice:
                            voice = await submit_event_voice(session, event)
                            if voice:
                                event_payload["voice"] = voice
                        payload = json.dumps(event_payload, ensure_ascii=False)
                        yield f"event: {event_name}\ndata: {payload}\n\n"
                state_payload = json.dumps(
                    session.timeline.state.model_dump(mode="json"),
                    ensure_ascii=False,
                )
                yield f"event: scene_state\ndata: {state_payload}\n\n"
                yield "event: done\ndata: {}\n\n"
            except asyncio.CancelledError:
                logger.warning("Director stream cancelled session_id=%s turn_index=%s",
                               session.session_id, session.turn_index)
                raise
            except Exception as exc:
                logger.error("Director stream failed session_id=%s turn_index=%s error_type=%s",
                             session.session_id, session.turn_index, type(exc).__name__)
                translated = _translate_exception(exc)
                payload = json.dumps(
                    {"detail": translated.detail},
                    ensure_ascii=False,
                )
                yield f"event: error\ndata: {payload}\n\n"

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
        )

    return router

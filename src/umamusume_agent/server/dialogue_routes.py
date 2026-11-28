"""Single-character HTTP API; orchestration and persistence are injected."""
import asyncio
import json
import logging
import shutil
from contextlib import AsyncExitStack
from datetime import datetime
from types import SimpleNamespace
from typing import Any, AsyncGenerator, Dict, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from ..character import CharacterManager
from ..dialogue.history import (
    InvalidHistoryImport, collect_history_messages, has_recorded_dialogue, iter_user_history_files, load_history_memory,
    load_persistent_history,
    name_tokens, normalize_import_messages, parse_history_file, resolve_character_query_names,
)
from ..dialogue.protocol import is_json_reply_enabled, to_compact_context_message
from ..dialogue.history_order import history_timestamp_key
from ..dialogue.memory import canonical_message, checkpoint_history_payload, checkpoint_matches, checkpoint_payload
from ..dialogue.service import DialogueService
from ..llm_usage import DeepSeekUsageTracker
from ..input_limits import validate_history_size
from ..legacy_history import RESTORED_DIALOGUES
from ..tts import VoiceService
from .http_utils import translate_llm_exception
from .identity import Owner, check_owner
from .schemas import DialogueRequest, HistoryImportRequest, LoadCharacterRequest
from .sessions import DialogueSessionStore
from .dialogue_turns import execute_dialogue_turn, progress_events, stream_legacy_with_memory
from .tts_routes import should_generate_voice, submit_single_voice

logger = logging.getLogger(__name__)


def _same_context_message(previous: dict, incoming: dict) -> bool:
    context = to_compact_context_message(incoming)
    return previous == context or canonical_message(previous) == canonical_message(context)


def create_dialogue_router(
    *, service: DialogueService, session_store: DialogueSessionStore,
    character_manager: CharacterManager, voice_service: VoiceService,
    usage_tracker: DeepSeekUsageTracker, settings, compactor,
) -> APIRouter:
    router = APIRouter()

    def owned_session(session_id: str, owner: str):
        session = session_store.get(session_id, owner=owner)
        if session is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        return session

    @router.post("/load_character")
    async def load_character(request: LoadCharacterRequest, owner: Owner):
        """
        加载角色并创建会话

        返回: {session_id: str, character_name: str, system_prompt: str}
        """
        check_owner(owner, request.user_uuid)
        try:
            logger.info(f"Loading character: {request.character_name}")

            # 加载角色配置
            character = await character_manager.load_character(
                request.character_name,
                force_rebuild=request.force_rebuild
            )

            # 创建会话
            session = session_store.create(character, user_uuid=owner)

            return {
                "session_id": session.session_id,
                "user_uuid": session.user_uuid,
                "character_id": character.id,
                "character_name": character.name_zh,
                "character_name_jp": character.name_jp,
                "system_prompt": character.get_system_prompt(),
                "personality": character.personality.model_dump(),
                "created_at": session.created_at.isoformat(),
                "restored_history_messages": len(session.history),
                "context_checkpoint": checkpoint_payload(session),
                "context_checkpoints": checkpoint_history_payload(session),
                "voice_preview_url": (
                    voice_service.preview_url(character)
                    if settings.ENABLE_TTS and character.get_voice_config().get("ref_audio_path")
                    else None
                ),
            }

        except FileNotFoundError as e:
            logger.error(f"Character not found: {e}")
            raise HTTPException(status_code=404, detail=f"角色未找到: {request.character_name}。请先构建角色配置。")

        except Exception as e:
            logger.error(f"Failed to load character: {e}")
            raise HTTPException(status_code=500, detail="加载角色失败")

    @router.post("/chat")
    async def chat(request: DialogueRequest, owner: Owner):
        """
        发送消息并获取回复（非流式）

        返回: {action: str, dialogue: str, message: object, voice: object (optional)}
        """
        session = owned_session(request.session_id, owner)

        try:
            turn_result, result = await execute_dialogue_turn(
                request=request, session=session, service=service,
                compactor=compactor, usage_tracker=usage_tracker,
            )

            # TTS submission is quick; translation and Fish Speech run inside the
            # project-local MCP server after this API response returns.
            if should_generate_voice(request, session, turn_result.reply, enabled=settings.ENABLE_TTS):
                voice_info = await submit_single_voice(
                    voice_service,
                    session,
                    utterance_id=turn_result.utterance_id,
                    dialogue=turn_result.reply.dialogue,
                    target_actor_ids=turn_result.target_actor_ids,
                )
                if voice_info:
                    result["voice"] = voice_info

            return result

        except Exception as e:
            logger.error(f"Chat failed: {e}")
            raise translate_llm_exception(e)

    @router.post("/chat_stream")
    async def chat_stream(request: DialogueRequest, owner: Owner):
        """
        发送消息并流式获取回复

        返回: SSE 流
        """
        session = owned_session(request.session_id, owner)

        async def event_generator() -> AsyncGenerator[str, None]:
            try:
                if is_json_reply_enabled(settings):
                    async for kind, data in progress_events(lambda notify: execute_dialogue_turn(
                        request=request, session=session, service=service,
                        compactor=compactor, usage_tracker=usage_tracker, on_progress=notify,
                    )):
                        if kind == "heartbeat":
                            yield ": keepalive\n\n"
                        elif kind == "context_status":
                            yield f"event: context_status\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                        else:
                            turn_result, result = data
                    payload = json.dumps(result, ensure_ascii=False)
                    yield f"event: structured_reply\ndata: {payload}\n\n"

                    if should_generate_voice(
                        request,
                        session,
                        turn_result.reply,
                        enabled=settings.ENABLE_TTS,
                    ):
                        voice_info = await submit_single_voice(
                            voice_service,
                            session,
                            utterance_id=turn_result.utterance_id,
                            dialogue=turn_result.reply.dialogue,
                            target_actor_ids=turn_result.target_actor_ids,
                        )
                        if voice_info:
                            voice_payload = json.dumps(
                                voice_info,
                                ensure_ascii=False,
                            )
                            yield (
                                "event: voice_pending\n"
                                f"data: {voice_payload}\n\n"
                            )
                    yield f"event: done\ndata: {{}}\n\n"
                    return

                async for event in stream_legacy_with_memory(
                    request=request, session=session, runtime=service.runtime,
                    settings=settings, voice_service=voice_service,
                    enable_tts=settings.ENABLE_TTS, llm_usage_tracker=usage_tracker,
                    compactor=compactor,
                ):
                    yield event
            except asyncio.CancelledError:
                logger.info("Dialogue stream cancelled session_id=%s", session.session_id)
                raise
            except Exception as e:
                logger.error(f"Stream chat failed: {e}")
                translated = translate_llm_exception(e)
                yield f"event: error\ndata: {translated.detail}\n\n"

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream"
        )

    @router.get("/sessions")
    async def list_sessions(owner: Owner):
        """列出当前浏览器的活跃会话"""
        return [
            {
                "session_id": s.session_id,
                "user_uuid": s.user_uuid,
                "character_name": s.character.name_zh,
                "created_at": s.created_at.isoformat(),
                "last_active_at": s.last_active_at.isoformat(),
                "message_count": s.message_count,
                "history_size": len(s.history),
            }
            for s in session_store.sessions.values() if s.user_uuid == owner and not session_store.is_expired(s)
        ]

    @router.delete("/session/{session_id}")
    async def delete_session(session_id: str, owner: Owner):
        """删除会话"""
        session = owned_session(session_id, owner)
        async with session.lock:
            session_store.sessions.pop(session_id, None)
            session.mark_closed("deleted_by_api")
        return {"status": "deleted", "session_id": session_id}

    @router.get("/session/{session_id}/context")
    async def get_context(session_id: str, owner: Owner):
        session = owned_session(session_id, owner)
        return {"context_checkpoint": checkpoint_payload(session),
                "context_checkpoints": checkpoint_history_payload(session),
                "history_size": len(session.history), "busy": session.lock.locked()}

    @router.get("/history")
    async def get_history(
        owner: Owner,
        character_name: Optional[str] = None,
        limit: int = 200,
        restored_only: bool = False,
    ):
        """查询用户历史对话，支持按角色过滤。"""
        if limit < 0:
            raise HTTPException(status_code=400, detail="limit must be >= 0")

        all_messages = collect_history_messages(
            session_store.history_dir, owner,
            character_name=character_name, character_manager=character_manager, restored_only=restored_only,
        )
        total_messages = len(all_messages)
        if limit > 0:
            messages = all_messages[-limit:]
        else:
            messages = all_messages

        summary_by_character: Dict[str, Dict[str, Any]] = {}
        for item in all_messages:
            character_key = str(item.get("character_name_en") or "unknown")
            summary = summary_by_character.setdefault(
                character_key,
                {
                    "character_name_en": character_key,
                    "message_count": 0,
                    "last_message_at": "",
                },
            )
            summary["message_count"] += 1
            timestamp = str(item.get("timestamp") or "")
            if timestamp and history_timestamp_key(timestamp) > history_timestamp_key(summary["last_message_at"]):
                summary["last_message_at"] = timestamp

        characters = sorted(
            summary_by_character.values(),
            key=lambda item: history_timestamp_key(item["last_message_at"]),
            reverse=True,
        )

        result = {
            "user_uuid": owner,
            "character_name": character_name,
            "total_messages": total_messages,
            "returned_messages": len(messages),
            "limit": limit,
            "messages": messages,
            "characters": characters,
            "has_restored_archive": (session_store.history_dir / owner / RESTORED_DIALOGUES).is_dir(),
        }
        if restored_only and character_name and len(messages) == total_messages and messages:
            try:
                character = await character_manager.load_character(character_name)
            except (FileNotFoundError, ValueError):
                return result
            view = SimpleNamespace(user_uuid=owner, character=character, context_builder=session_store.context_builder,
                                   history=[to_compact_context_message(item) for item in messages])
            view.checkpoint, view.checkpoints = load_history_memory(session_store.history_dir, view, restored_only=True)
            result.update(context_checkpoint=checkpoint_payload(view), context_checkpoints=checkpoint_history_payload(view))
        return result

    @router.post("/history/import")
    async def import_history(request: HistoryImportRequest, owner: Owner):
        """导入历史对话到当前 session，使其参与后续 LLM 上下文。"""
        session = owned_session(request.session_id, owner)

        if request.messages:
            try:
                messages = normalize_import_messages(request.messages)
            except InvalidHistoryImport as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        elif request.replace_current:
            messages = []
        else:
            raise HTTPException(status_code=400, detail="No valid messages to import")
        source = (request.source or "manual").strip()[:80] or "manual"
        replace_current = request.replace_current
        checkpoint = request.context_checkpoint
        checkpoints = request.context_checkpoints
        async with session.lock:
            try:
                # Normalization can expand legacy representations; check the
                # effective import (and existing history for append) before any
                # clear/write in import_messages.
                prospective = messages if replace_current else [*session.history, *messages]
                validate_history_size(prospective, checkpoint, checkpoints)
            except ValueError as exc:
                raise HTTPException(status_code=413, detail=str(exc)) from exc
            if source == "browser_recovery":
                # Other tabs have separate sessions. Check their committed turns and
                # clears too, then append only the missing suffix under this lock.
                directory = session_store.history_dir
                persisted = load_persistent_history(directory, owner, session.character, history_max_messages=0)
                expected = persisted[-session.history_max_messages:] if session.history_max_messages else persisted
                if (session.history != expected or len(persisted) > len(messages)
                        or (not persisted and has_recorded_dialogue(directory, owner, session.character))
                        or not all(_same_context_message(a, b) for a, b in zip(persisted, messages))):
                    raise HTTPException(status_code=409, detail="服务器历史已有更新，已保留现有记录。")
                messages = messages[len(persisted):]
                replace_current = not persisted
                if session.checkpoint:
                    if not checkpoint or session.checkpoint.revision >= checkpoint.revision:
                        checkpoint = session.checkpoint
                    else:
                        next_history = [*session.history, *(to_compact_context_message(m) for m in messages)]
                        if not checkpoint_matches(session, checkpoint, next_history):
                            checkpoint = session.checkpoint
                audits = {cp.checkpoint_id: cp for cp in session.checkpoints}
                for cp in checkpoints or ():
                    audits.setdefault(cp.checkpoint_id, cp)
                checkpoints = list(audits.values())
            if messages or replace_current or checkpoint != session.checkpoint or checkpoints != session.checkpoints:
                session.import_messages(messages, replace_current=replace_current, source=source,
                                        checkpoint=checkpoint, checkpoints=checkpoints)

        return {
            "status": "imported",
            "session_id": session.session_id,
            "user_uuid": session.user_uuid,
            "character_name": session.character.name_en or session.character.name_zh,
            "imported_messages": len(messages),
            "history_size": len(session.history),
            "replace_current": replace_current,
            "context_checkpoint": checkpoint_payload(session),
            "context_checkpoints": checkpoint_history_payload(session),
        }

    @router.delete("/history")
    async def clear_history(owner: Owner, character_name: str):
        """清除指定用户与指定角色的历史对话。"""
        query_names = resolve_character_query_names(character_name, character_manager)
        query_tokens = name_tokens(query_names)
        if not query_tokens:
            raise HTTPException(status_code=400, detail="character_name is required")

        # Serialize clear with in-flight compaction, import and generation.
        matching = [s for s in session_store.sessions.values()
                    if s.user_uuid == owner and name_tokens([
                        s.character.name_en, s.character.name_zh, s.character.name_jp,
                    ]) & query_tokens]
        async with AsyncExitStack() as locks:
            for session in sorted(matching, key=lambda item: item.session_id):
                await locks.enter_async_context(session.lock)
            deleted_files = 0
            deleted_messages = 0
            for history_file in iter_user_history_files(session_store.history_dir, owner):
                try:
                    file_messages, file_character_names = parse_history_file(history_file)
                except Exception:
                    logger.exception("Failed to parse history file: %s", history_file)
                    continue

                file_tokens = name_tokens(list(file_character_names))
                if not (file_tokens & query_tokens):
                    continue

                deleted_messages += len(file_messages)
                session_dir = history_file.parent
                try:
                    shutil.rmtree(session_dir)
                    deleted_files += 1
                except FileNotFoundError:
                    continue
                except Exception:
                    logger.exception("Failed to remove history directory: %s", session_dir)

            cleared_active_sessions = 0
            for session in session_store.sessions.values():
                if session.user_uuid != owner:
                    continue
                session_tokens = name_tokens(
                    [
                        session.character.name_en,
                        session.character.name_zh,
                        session.character.name_jp,
                    ]
                )
                if not (session_tokens & query_tokens):
                    continue
                session.checkpoint = None
                session.checkpoints = []
                session.history.clear()
                session.message_count = 0
                session._append_history_event(
                    {
                        "event": "history_cleared",
                        "character_query": character_name,
                        "cleared_at": datetime.now().isoformat(),
                    }
                )
                cleared_active_sessions += 1

        return {
            "status": "deleted",
            "user_uuid": owner,
            "character_name": character_name,
            "deleted_files": deleted_files,
            "deleted_messages": deleted_messages,
            "cleared_active_sessions": cleared_active_sessions,
        }

    @router.get("/characters")
    async def list_characters():
        """列出所有可用角色"""
        try:
            characters = character_manager.list_characters()
            return {"characters": characters}
        except Exception as e:
            logger.error(f"Failed to list characters: {e}")
            raise HTTPException(status_code=500, detail=f"获取角色列表失败: {str(e)}")


    return router

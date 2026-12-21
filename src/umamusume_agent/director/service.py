"""Director-mode session creation and bounded sequential orchestration."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from ..character import CharacterManager
from ..dialogue.models import (
    ActorRef,
    CharacterReplyContext,
    DialogueInputEvent,
    actor_from_character,
    default_player_actor,
)
from ..dialogue.runtime import CharacterRuntime
from ..dialogue.token_budget import capture_prompt_usage, calibrate
from ..llm_diagnostics import llm_request_scope
from ..legacy_history import RESTORED_SCENES
from .context import CharacterSceneContextBuilder, DirectorContextBuilder
from .history import (
    InvalidSceneHistory,
    create_scene_history_path,
    delete_scene_history,
    matching_scene_histories,
    iter_scene_history_files,
    load_scene_history,
    scene_history_summary,
)
from .models import (
    ActorInstance,
    CustomSceneDefinition,
    DirectorStageAction,
    SceneEvent,
    SceneRecoverySnapshot,
    SceneState,
    SceneStatePatch,
    SceneTemplate,
)
from .runtime import DirectorRuntime
from .session import SceneSession
from .templates import SceneTemplateRepository
from .recovery import SceneRecovery
from .compaction import SceneCompactor
from .memory import apply_memory_threads, regeneration_messages


logger = logging.getLogger(__name__)


class StageReplyError(RuntimeError):
    """The character runtime exhausted its retries without a usable Stage reply."""


class DirectorService:
    def __init__(
        self,
        *,
        character_manager: CharacterManager,
        character_runtime: CharacterRuntime,
        director_runtime: DirectorRuntime,
        template_repository: SceneTemplateRepository,
        director_context_builder: DirectorContextBuilder,
        character_context_builder: CharacterSceneContextBuilder,
        history_dir: Path,
        max_participants: int,
    ):
        self.character_manager = character_manager
        self.character_runtime = character_runtime
        self.director_runtime = director_runtime
        self.template_repository = template_repository
        self.director_context_builder = director_context_builder
        self.character_context_builder = character_context_builder
        self.history_dir = history_dir
        self.max_participants = max(1, max_participants)
        self.compactor = SceneCompactor(
            runtime=character_runtime, settings=director_context_builder.settings,
            director_builder=director_context_builder, character_builder=character_context_builder,
        )
        self.recovery = SceneRecovery(
            character_manager=character_manager,
            director_context_builder=director_context_builder,
            character_context_builder=character_context_builder,
            history_dir=history_dir,
            max_participants=self.max_participants,
            narrator=self._narrator_actor(),
        )

    @staticmethod
    def _stage_action_options(stage_context: dict | None) -> dict:
        if stage_context is None or "allowed_actions" not in stage_context:
            return {}
        options = {"allowed_stage_action_types": set(stage_context["allowed_actions"])}
        if "activity.invite" in options["allowed_stage_action_types"]:
            options["invitation_kinds"] = {item["kind"] for item in stage_context.get("invitation_options", [])}
        return options

    @staticmethod
    def _stage_anchor_ids(stage_context: dict | None) -> set[str] | None:
        if stage_context is None:
            return None
        anchors = stage_context.get("anchors")
        if not isinstance(anchors, list):
            return set()
        return {
            anchor["id"]
            for anchor in anchors
            if isinstance(anchor, dict) and isinstance(anchor.get("id"), str)
        }

    @staticmethod
    def _stage_actor_ids(stage_context: dict | None) -> set[str] | None:
        if stage_context is None:
            return None
        actors = stage_context.get("actors")
        if not isinstance(actors, list):
            return set()
        return {
            actor["actor_id"]
            for actor in actors
            if isinstance(actor, dict) and isinstance(actor.get("actor_id"), str)
        }

    @staticmethod
    def _stage_travel_destinations(
        stage_context: dict | None,
    ) -> dict[str, set[str]] | None:
        if stage_context is None:
            return None
        destinations = stage_context.get("travel_destinations")
        if not isinstance(destinations, list):
            return {}
        allowed: dict[str, set[str]] = {}
        for destination in destinations:
            if not isinstance(destination, dict):
                continue
            scene_id = destination.get("scene_id")
            if not isinstance(scene_id, str) or not scene_id:
                continue
            spawn_ids = destination.get("spawn_ids")
            if not isinstance(spawn_ids, list):
                continue
            allowed.setdefault(scene_id, set()).update(
                spawn_id
                for spawn_id in spawn_ids
                if isinstance(spawn_id, str)
            )
        return allowed

    async def create_session(
        self,
        *,
        user_uuid: str,
        template_id: str | None,
        character_names: list[str],
        custom_scene: CustomSceneDefinition | None = None,
        story_outline: str = "",
        stage_player: ActorRef | None = None,
    ) -> SceneSession:
        normalized_names = [name.strip() for name in character_names if name.strip()]
        if not normalized_names:
            raise ValueError("至少选择一个角色")
        if len(normalized_names) > self.max_participants:
            raise ValueError(f"导演模式最多选择 {self.max_participants} 个角色")

        characters = []
        seen_ids: set[str] = set()
        for name in normalized_names:
            character = await self.character_manager.load_character(name)
            if character.id in seen_ids:
                continue
            seen_ids.add(character.id)
            characters.append(character)
        if not characters:
            raise ValueError("没有可用角色")

        template = self._resolve_scene_template(
            template_id=template_id,
            custom_scene=custom_scene,
        )
        if stage_player is not None and stage_player.character_id in seen_ids:
            raise ValueError("Stage 玩家不能同时作为受控角色参加")
        player = stage_player or default_player_actor()
        participants = [ActorInstance(actor=player, position="场景内")]
        character_map = {}
        for character in characters:
            actor = actor_from_character(character)
            participants.append(ActorInstance(actor=actor, position="场景内"))
            character_map[actor.actor_id] = character

        director_thread = self.director_context_builder.create_thread(
            template=template,
            participants=participants,
            story_outline=story_outline,
        )
        actor_threads = {
            character.id: self.character_context_builder.create_thread(
                character=character,
                template=template,
                participants=participants,
            )
            for character in characters
        }
        session_id = uuid4().hex
        created_at = datetime.now()
        history_file = create_scene_history_path(
            self.history_dir,
            user_uuid=user_uuid,
            template_id=template.template_id,
            session_id=session_id,
            created_at=created_at,
        )
        session = SceneSession(
            session_id=session_id,
            user_uuid=user_uuid,
            template=template,
            player=player,
            participants=participants,
            characters=character_map,
            director_thread=director_thread,
            actor_threads=actor_threads,
            history_file=history_file,
            story_outline=story_outline,
        )
        if template.opening_narration.strip():
            session.append_event(
                SceneEvent(
                    event_type="narration",
                    actor=self._narrator_actor(),
                    content=template.opening_narration.strip(),
                )
            )
        return session

    def _resolve_scene_template(
        self,
        *,
        template_id: str | None,
        custom_scene: CustomSceneDefinition | None,
    ) -> SceneTemplate:
        normalized_template_id = (template_id or "").strip()
        if custom_scene is not None and normalized_template_id:
            raise ValueError("场景预设和自定义场景只能选择一种")
        if custom_scene is None:
            if not normalized_template_id:
                raise ValueError("请选择场景预设或填写自定义场景")
            return self.template_repository.get(normalized_template_id)

        state = custom_scene.initial_state
        location = state.location.strip()
        if not location:
            raise ValueError("自定义场景必须填写地点")
        normalized_state = SceneState(
            location=location,
            sub_location=(state.sub_location or "").strip() or None,
            time=state.time.strip(),
            weather=state.weather.strip(),
            lighting=state.lighting.strip(),
            atmosphere=state.atmosphere.strip(),
            ambient_sound=state.ambient_sound.strip(),
            props=[item.strip() for item in state.props if item.strip()],
        )
        tags = [item.strip() for item in custom_scene.tags if item.strip()]
        return SceneTemplate(
            template_id=f"custom_{uuid4().hex[:12]}",
            name=custom_scene.name.strip() or "自定义场景",
            description=custom_scene.description.strip(),
            initial_state=normalized_state,
            opening_narration=custom_scene.opening_narration.strip(),
            tags=list(dict.fromkeys(["自定义", *tags])),
        )

    def list_history(self, *, user_uuid: str, limit: int = 50) -> list[dict]:
        summaries = {}
        has_legacy = (self.history_dir / user_uuid / RESTORED_SCENES).is_dir()
        for path in iter_scene_history_files(self.history_dir, user_uuid=user_uuid):
            try:
                history = load_scene_history(path)
            except InvalidSceneHistory:
                continue
            if history.user_uuid != user_uuid or history.session_id in summaries:
                continue
            summaries[history.session_id] = scene_history_summary(history)
            if not has_legacy and limit > 0 and len(summaries) >= limit:
                break
        result = list(summaries.values())
        if has_legacy:
            result.sort(key=lambda item: item['updated_at'], reverse=True)
        return result[:limit] if limit > 0 else result

    async def restore_session(self, *, user_uuid: str, session_id: str, restored_only: bool = False) -> SceneSession:
        return await self.recovery.restore_session(
            user_uuid=user_uuid, session_id=session_id, restored_only=restored_only,
        )

    async def recover_browser_snapshot(
        self, *, user_uuid: str, snapshot: SceneRecoverySnapshot,
    ) -> SceneSession:
        return await self.recovery.recover_browser_snapshot(
            user_uuid=user_uuid, snapshot=snapshot,
        )

    def delete_history(self, *, user_uuid: str, session_id: str) -> None:
        matches = list(matching_scene_histories(self.history_dir, user_uuid=user_uuid, session_id=session_id))
        if not matches:
            raise FileNotFoundError('导演场景历史不存在')
        for history in matches:
            delete_scene_history(history, history_dir=self.history_dir)

    @staticmethod
    def _narrator_actor() -> ActorRef:
        return ActorRef(
            actor_id="narrator",
            actor_type="narrator",
            display_name="环境",
            role_in_scene="environment",
        )

    @staticmethod
    def _director_actor() -> ActorRef:
        return ActorRef(
            actor_id="director",
            actor_type="director",
            display_name="导演",
            role_in_scene="director",
        )

    def _append_input_event(
        self,
        session: SceneSession,
        item: DialogueInputEvent,
    ) -> SceneEvent:
        content = item.content.strip()
        if not content:
            raise ValueError("场景事件内容不能为空")
        event_type = item.event_type or "dialogue"
        actor = item.speaker
        if actor is None:
            actor = (
                self._narrator_actor()
                if event_type in {"scene_event", "narration"}
                else session.player
            )
        if actor.actor_id not in {session.player.actor_id, "narrator"}:
            raise ValueError("导演模式 V1 只允许训练员或环境提交输入事件")
        targets = [
            target
            for target in (item.target_actor_ids or session.character_actor_ids)
            if target in session.character_actor_ids
        ]
        return session.append_event(
            SceneEvent(
                turn_index=session.turn_index,
                event_type=event_type,
                actor=actor,
                target_actor_ids=list(dict.fromkeys(targets)),
                content=content,
            )
        )

    @staticmethod
    def _scene_patch_content(patch: SceneStatePatch) -> str:
        updates = patch.updates()
        labels = {
            "location": "地点",
            "sub_location": "位置",
            "time": "时间",
            "weather": "天气",
            "lighting": "光线",
            "atmosphere": "氛围",
            "ambient_sound": "环境声",
            "props": "场景物品",
        }
        parts = []
        for key, value in updates.items():
            rendered = "、".join(value) if isinstance(value, list) else str(value)
            parts.append(f"{labels.get(key, key)}变为{rendered}")
        return "；".join(parts)

    @staticmethod
    def _validate_inputs(session, input_events):
        for item in input_events:
            if not item.content.strip():
                raise ValueError("场景事件内容不能为空")
            if item.speaker and item.speaker.actor_id not in {session.player.actor_id, "narrator"}:
                raise ValueError("导演模式 V1 只允许训练员或环境提交输入事件")

    async def stream_turn(
        self,
        session: SceneSession,
        input_events: list[DialogueInputEvent],
        *,
        stage_context: dict | None = None,
        allowed_stage_actor_ids: set[str] | None = None,
        remote_stage_actor_ids: set[str] | None = None,
        allowed_dialogue_actor_ids: set[str] | None = None,
        stage_actions_output: list[DirectorStageAction] | None = None,
        on_progress=None,
    ) -> AsyncIterator[SceneEvent]:
        if not input_events:
            raise ValueError("至少需要一个输入事件")

        async with session.lock:
            self._validate_inputs(session, input_events)
            await self.compactor.prepare(session, input_events, stage_context=stage_context, on_progress=on_progress)
            session.turn_index += 1
            fallback_actor_ids: list[str] = []
            for item in input_events:
                event = self._append_input_event(session, item)
                fallback_actor_ids.extend(event.target_actor_ids)
                yield event

            if stage_context is None:
                self.director_context_builder.append_turn(
                    session.director_thread,
                    timeline=session.timeline,
                )
            else:
                append_stage_turn = getattr(
                    self.director_context_builder,
                    "append_stage_turn",
                    None,
                )
                if append_stage_turn is None:
                    raise ValueError("当前导演会话不支持舞台上下文")
                append_stage_turn(
                    session.director_thread,
                    timeline=session.timeline,
                    stage_context=stage_context,
                )
            dialogue_actor_ids = set(session.character_actor_ids)
            if allowed_dialogue_actor_ids is not None:
                dialogue_actor_ids.intersection_update(allowed_dialogue_actor_ids)
            plan_messages = session.director_thread.snapshot()
            self.compactor.ensure_capacity(session.director_thread, plan_messages)
            with llm_request_scope(
                purpose="director_plan" if stage_context is None else "stage_plan",
                session_id=session.session_id,
                turn_index=session.turn_index,
                actor_id="director",
            ), capture_prompt_usage() as usage:
                plan = await self.director_runtime.generate_plan(
                    plan_messages,
                    allowed_actor_ids=dialogue_actor_ids,
                    allowed_target_ids={
                        session.player.actor_id,
                        *dialogue_actor_ids,
                    },
                    fallback_actor_ids=list(dict.fromkeys(fallback_actor_ids)),
                    allowed_anchor_ids=self._stage_anchor_ids(stage_context),
                    allowed_stage_actor_ids=allowed_stage_actor_ids,
                    **self._stage_action_options(stage_context),
                    allowed_stage_target_actor_ids=self._stage_actor_ids(stage_context),
                    remote_stage_actor_ids=remote_stage_actor_ids,
                    allowed_travel_destinations=self._stage_travel_destinations(
                        stage_context
                    ),
                )
            calibrate(session.director_thread, plan_messages, usage)
            self.director_context_builder.record_plan(
                session.director_thread,
                plan,
            )
            session.append_event(
                SceneEvent(
                    turn_index=session.turn_index,
                    event_type="director_plan",
                    actor=self._director_actor(),
                    content=plan.model_dump_json(exclude_none=True),
                    model_content=plan.model_content,
                    visible_to=[],
                    hidden=True,
                )
            )

            if stage_actions_output is not None:
                stage_actions_output.extend(plan.stage_actions)

            if plan.scene_patch.updates():
                scene_event = session.append_event(
                    SceneEvent(
                        turn_index=session.turn_index,
                        event_type="scene_change",
                        actor=self._narrator_actor(),
                        content=self._scene_patch_content(plan.scene_patch),
                        scene_patch=plan.scene_patch,
                    )
                )
                yield scene_event

            if plan.narration.strip():
                narration_event = session.append_event(
                    SceneEvent(
                        turn_index=session.turn_index,
                        event_type="narration",
                        actor=self._narrator_actor(),
                        content=plan.narration.strip(),
                    )
                )
                yield narration_event

            participant_by_id = {
                item.actor.actor_id: item
                for item in session.participants
            }
            for speaker_plan in plan.speakers:
                character = session.characters[speaker_plan.actor_id]
                actor = participant_by_id[speaker_plan.actor_id].actor
                thread = session.actor_threads[speaker_plan.actor_id]
                session.append_event(
                    SceneEvent(
                        turn_index=session.turn_index,
                        event_type="actor_directive",
                        actor=self._director_actor(),
                        target_actor_ids=[speaker_plan.actor_id],
                        visible_to=[speaker_plan.actor_id],
                        content=speaker_plan.intent,
                        hidden=True,
                    )
                )
                context = self.character_context_builder.build_reply_context(
                    thread,
                    actor=actor,
                    timeline=session.timeline,
                    intent=speaker_plan.intent,
                    target_actor_ids=speaker_plan.target_actor_ids,
                )
                self.compactor.ensure_capacity(thread, context.messages)
                with llm_request_scope(
                    purpose="scene_reply" if stage_context is None else "stage_reply",
                    session_id=session.session_id,
                    turn_index=session.turn_index,
                    actor_id=actor.actor_id,
                    actor_reply_index=thread.reply_count + 1,
                ), capture_prompt_usage() as usage:
                    reply = await self.character_runtime.generate_reply(context)
                if stage_context is not None and reply.source_format == "parse_error":
                    raise StageReplyError()
                calibrate(thread, context.messages, usage)
                self.character_context_builder.record_reply(thread, reply)
                reply_event = session.append_event(
                    SceneEvent(
                        turn_index=session.turn_index,
                        event_type="character_reply",
                        actor=actor,
                        target_actor_ids=speaker_plan.target_actor_ids,
                        action=reply.action,
                        dialogue=reply.dialogue,
                        content=reply.dialogue,
                        source_format=reply.source_format,
                        model_content=reply.model_content,
                    )
                )
                # The actor's own reply is already the assistant tail in its
                # prompt thread, so do not project it again as a user event.
                thread.last_seen_sequence = reply_event.sequence
                yield reply_event
                if reply.source_format == "parse_error":
                    # Do not let a synthetic parse-failure fallback influence
                    # another character in the same turn.
                    break

    async def regenerate_reply(
        self,
        session: SceneSession,
        *,
        event_id: str,
    ) -> SceneEvent:
        async with session.lock:
            public_events = session.timeline.public_events()
            if not public_events or public_events[-1].event_id != event_id:
                raise ValueError("只能重新生成场景中最新的一条角色回复")
            original = public_events[-1]
            if (
                original.event_type != "character_reply"
                or original.actor is None
                or original.actor.actor_id not in session.characters
            ):
                raise ValueError("最新事件不是可重新生成的角色回复")

            actor_id = original.actor.actor_id
            thread = session.actor_threads[actor_id]
            base_messages = thread.snapshot()
            if (
                not base_messages
                or base_messages[-1].get("role") != "assistant"
            ):
                # A compaction can commit just before cancellation / a failed
                # new turn. The latest archived reply is still regenerable.
                base_messages = regeneration_messages(session, actor_id, original)
            else:
                base_messages.pop()
            retry_messages = [
                *base_messages,
                {
                    "role": "user",
                    "content": (
                        "上一条回复已被用户判定为不合适并作废。"
                        "不要复述错误内容；保持当前角色身份、称呼关系与"
                        "已经发生的场景事实，重新给出自然回应。"
                    ),
                },
            ]
            self.compactor.ensure_capacity(thread, retry_messages)
            with llm_request_scope(
                purpose="scene_reply",
                operation="user_regenerate",
                session_id=session.session_id,
                turn_index=session.turn_index,
                actor_id=actor_id,
                actor_reply_index=thread.reply_count,
            ), capture_prompt_usage() as usage:
                reply = await self.character_runtime.generate_reply(
                    CharacterReplyContext(messages=retry_messages)
                )
            calibrate(thread, retry_messages, usage)

            # Commit the prompt-thread replacement only after generation
            # succeeds. The retry-only instruction is intentionally transient:
            # persisted/restored threads keep the original stable prefix with
            # the corrected assistant tail.
            thread.messages = base_messages
            thread.reply_count = max(0, thread.reply_count - 1)
            self.character_context_builder.record_reply(thread, reply)
            replacement = session.replace_event(
                event_id,
                SceneEvent(
                    event_type="character_reply",
                    actor=original.actor,
                    target_actor_ids=original.target_actor_ids,
                    action=reply.action,
                    dialogue=reply.dialogue,
                    content=reply.dialogue,
                    source_format=reply.source_format,
                    model_content=reply.model_content,
                    created_at=datetime.now(),
                ),
            )
            thread.last_seen_sequence = replacement.sequence
            if session.checkpoint and session.checkpoint.trigger_event_id == replacement.event_id:
                # This reply is still verbatim in the shared checkpoint tail.
                # Rebuild *all* seeds so neither Director nor a silent actor
                # continues to see the revoked version after a checkpoint-only
                # commit followed by user regeneration.
                apply_memory_threads(session, session.checkpoint)
            return replacement

    async def execute_turn(
        self,
        session: SceneSession,
        input_events: list[DialogueInputEvent],
    ) -> list[SceneEvent]:
        return [
            event
            async for event in self.stream_turn(session, input_events)
        ]

    async def execute_single_character_stage_turn(
        self,
        session: SceneSession,
        input_events: list[DialogueInputEvent],
        *,
        stage_context: dict,
        allowed_stage_actor_ids: set[str],
        remote_stage_actor_ids: set[str] | None = None,
        actor_id: str | None = None,
    ) -> tuple[list[SceneEvent], list[DirectorStageAction]]:
        """Generate the character reply, then let Director stage that reply."""

        if not input_events:
            raise ValueError("至少需要一个输入事件")
        if actor_id is None and len(session.characters) == 1:
            actor_id = session.character_actor_ids[0]
        if actor_id not in session.characters:
            raise ValueError("单角色舞台回合需要一名已绑定的会话角色")

        async with session.lock:
            self._validate_inputs(session, input_events)
            await self.compactor.prepare(session, input_events, stage_context=stage_context)
            session.turn_index += 1
            events = [
                self._append_input_event(session, item)
                for item in input_events
            ]
            participant = next(
                item
                for item in session.participants
                if item.actor.actor_id == actor_id
            )
            actor = participant.actor
            intent = (
                f"直接回应玩家（{session.player.display_name}）的最新输入。"
                "行动要求可以表达意愿，等待游戏确认实际结果。不要替玩家发言。"
            )
            session.append_event(
                SceneEvent(
                    turn_index=session.turn_index,
                    event_type="actor_directive",
                    actor=self._director_actor(),
                    target_actor_ids=[actor_id],
                    visible_to=[actor_id],
                    content=intent,
                    hidden=True,
                )
            )
            thread = session.actor_threads[actor_id]
            context = self.character_context_builder.build_reply_context(
                thread,
                actor=actor,
                timeline=session.timeline,
                intent=intent,
                target_actor_ids=[session.player.actor_id],
            )
            self.compactor.ensure_capacity(thread, context.messages)
            with llm_request_scope(
                purpose="stage_reply",
                session_id=session.session_id,
                turn_index=session.turn_index,
                actor_id=actor_id,
                actor_reply_index=thread.reply_count + 1,
            ), capture_prompt_usage() as usage:
                reply = await self.character_runtime.generate_reply(context)
            if reply.source_format == "parse_error":
                raise StageReplyError()
            calibrate(thread, context.messages, usage)
            self.character_context_builder.record_reply(thread, reply)
            reply_event = session.append_event(
                SceneEvent(
                    turn_index=session.turn_index,
                    event_type="character_reply",
                    actor=actor,
                    target_actor_ids=[session.player.actor_id],
                    action=reply.action,
                    dialogue=reply.dialogue,
                    content=reply.dialogue,
                    source_format=reply.source_format,
                    model_content=reply.model_content,
                )
            )
            thread.last_seen_sequence = reply_event.sequence
            events.append(reply_event)

            # The single-speaker director only proposes actions. Defer unread
            # events until the next turn that actually allows such a proposal.
            allowed = stage_context.get("allowed_actions")
            if allowed is not None and set(allowed) <= {"dialogue.say"}:
                return events, []

            append_stage_turn = getattr(
                self.director_context_builder,
                "append_stage_turn",
                None,
            )
            if append_stage_turn is None:
                raise ValueError("当前导演会话不支持舞台上下文")
            append_stage_turn(
                session.director_thread,
                timeline=session.timeline,
                stage_context=stage_context,
                action_only=True,
            )
            plan_messages = session.director_thread.snapshot()
            self.compactor.ensure_capacity(session.director_thread, plan_messages)
            with llm_request_scope(
                purpose="stage_plan",
                session_id=session.session_id,
                turn_index=session.turn_index,
                actor_id="director",
            ), capture_prompt_usage() as usage:
                plan = await self.director_runtime.generate_plan(
                    plan_messages,
                    allowed_actor_ids={actor_id},
                    allowed_target_ids={session.player.actor_id, actor_id},
                    fallback_actor_ids=[],
                    allowed_anchor_ids=self._stage_anchor_ids(stage_context),
                    allowed_stage_actor_ids=allowed_stage_actor_ids,
                    **self._stage_action_options(stage_context),
                    allowed_stage_target_actor_ids=self._stage_actor_ids(stage_context),
                    remote_stage_actor_ids=remote_stage_actor_ids,
                    allowed_travel_destinations=self._stage_travel_destinations(
                        stage_context
                    ),
                    require_speaker=False,
                )
            calibrate(session.director_thread, plan_messages, usage)
            self.director_context_builder.record_plan(
                session.director_thread,
                plan,
            )
            session.append_event(
                SceneEvent(
                    turn_index=session.turn_index,
                    event_type="director_plan",
                    actor=self._director_actor(),
                    content=plan.model_dump_json(exclude_none=True),
                    model_content=plan.model_content,
                    visible_to=[],
                    hidden=True,
                )
            )
            return events, list(plan.stage_actions)

    async def execute_stage_turn(
        self,
        session: SceneSession,
        input_events: list[DialogueInputEvent],
        *,
        stage_context: dict,
        allowed_stage_actor_ids: set[str],
        allowed_agent_actor_ids: set[str] | None = None,
        remote_stage_actor_ids: set[str] | None = None,
    ) -> tuple[list[SceneEvent], list[DirectorStageAction]]:
        stage_actions: list[DirectorStageAction] = []
        events = [
            event
            async for event in self.stream_turn(
                session,
                input_events,
                stage_context=stage_context,
                allowed_stage_actor_ids=allowed_stage_actor_ids,
                allowed_dialogue_actor_ids=allowed_agent_actor_ids,
                remote_stage_actor_ids=remote_stage_actor_ids,
                stage_actions_output=stage_actions,
            )
        ]
        return events, stage_actions

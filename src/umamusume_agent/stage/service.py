"""Turns Director output into data for a browser-owned StageRuntime."""

from __future__ import annotations

from dataclasses import dataclass

from ..dialogue.models import ActorRef, DialogueInputEvent
from ..director.models import SceneEvent
from ..director.service import DirectorService
from ..director.session import SceneSession
from .models import (
    AgentStageAction,
    CreateStageSessionRequest,
    LiveStageContext,
    StageActionType,
    StageActorBinding,
    StageDialogueAction,
)


@dataclass(frozen=True)
class StageTurnResult:
    events: list[SceneEvent]
    actions: list[AgentStageAction]


class StageSceneService:
    def __init__(self, director_service: DirectorService):
        self.director_service = director_service

    async def create_session(
        self, owner: str, request: CreateStageSessionRequest,
    ) -> SceneSession:
        player = None
        if request.player_character_name is not None:
            name = request.player_character_name.strip()
            if not name:
                raise ValueError("玩家角色名不能为空")
            character = await self.director_service.character_manager.load_character(name)
            player = ActorRef(
                actor_id="player", actor_type="umamusume", role_in_scene="player",
                character_id=character.id, display_name=character.name_zh,
            )
        return await self.director_service.create_session(
            user_uuid=owner, template_id=request.template_id,
            custom_scene=request.custom_scene, character_names=request.character_names,
            story_outline=request.story_outline, stage_player=player,
        )

    async def execute_turn(
        self,
        session: SceneSession,
        input_events: list[DialogueInputEvent],
        *,
        live_stage: LiveStageContext,
        actor_bindings: list[StageActorBinding],
        allowed_actions: list[StageActionType] | None = None,
    ) -> StageTurnResult:
        binding_by_agent = self._validate_bindings(
            session,
            input_events=input_events,
            live_stage=live_stage,
            actor_bindings=actor_bindings,
        )
        # Do not allow a browser-supplied speaker to change the session identity.
        def canonical_event(item: DialogueInputEvent) -> DialogueInputEvent:
            if not item.speaker:
                return item
            if item.speaker.actor_id == session.player.actor_id:
                return item.model_copy(update={"speaker": session.player})
            if item.speaker.actor_id == "narrator":
                return item.model_copy(update={"speaker": self.director_service._narrator_actor()})
            raise ValueError("Stage 输入事件的发言人只能是玩家或环境")

        input_events = [canonical_event(item) for item in input_events]
        allowed_stage_actor_ids = {
            binding.stage_actor_id for binding in actor_bindings
        }
        live_stage_actor_ids = {actor.actor_id for actor in live_stage.actors}
        remote_stage_actor_ids = allowed_stage_actor_ids - live_stage_actor_ids
        # Pathfinding belongs to the game. Keep the full request for replay
        # checks, but never serialize its route graph into the model context.
        stage_context = live_stage.model_dump(mode="json", exclude={"activity_paths"}, exclude_none=True)
        if "activity.invite" not in (allowed_actions or []):
            stage_context.pop("invitation_options", None)
        if allowed_actions is not None:
            stage_context["allowed_actions"] = allowed_actions
        stage_context["actor_bindings"] = [
            binding.model_dump(mode="json") for binding in actor_bindings
        ]
        player_stage_ids = [
            actor.actor_id
            for actor in live_stage.actors
            if actor.control_owner == "player"
        ]
        if len(player_stage_ids) != 1:
            raise ValueError("Stage 当前要求 live_stage 中恰好有一个 player")
        stage_context["logical_actor_bindings"] = [
            {
                "logical_actor_id": session.player.actor_id,
                "stage_actor_id": player_stage_ids[0],
            },
            *[
                {
                    "logical_actor_id": binding.agent_actor_id,
                    "stage_actor_id": binding.stage_actor_id,
                }
                for binding in actor_bindings
            ],
        ]
        if len(binding_by_agent) == 1:
            events, director_actions = await (
                self.director_service.execute_single_character_stage_turn(
                    session,
                    input_events,
                    actor_id=next(iter(binding_by_agent)),
                    stage_context=stage_context,
                    allowed_stage_actor_ids=allowed_stage_actor_ids,
                    remote_stage_actor_ids=remote_stage_actor_ids,
                )
            )
            actions = list(director_actions)
        else:
            events, director_actions = await self.director_service.execute_stage_turn(
                session,
                input_events,
                stage_context=stage_context,
                allowed_stage_actor_ids=allowed_stage_actor_ids,
                allowed_agent_actor_ids=set(binding_by_agent),
                remote_stage_actor_ids=remote_stage_actor_ids,
            )
            actions = list(director_actions)
        for event in events:
            if (
                event.event_type != "character_reply"
                or event.actor is None
                or not event.dialogue.strip()
            ):
                continue
            binding = binding_by_agent.get(event.actor.actor_id)
            if binding is None:
                continue
            actions.append(
                StageDialogueAction(
                    type="dialogue.say",
                    actor_id=binding.stage_actor_id,
                    text=event.dialogue.strip(),
                )
            )
        if allowed_actions is not None:
            slots = {a.id: a.available_slots for a in live_stage.anchors}
            actions = [
                a for a in actions
                if a.type in allowed_actions and a.actor_id in allowed_stage_actor_ids
                and (a.type != "actor.move_to" or (
                    a.anchor_id in slots and (not a.slot_id or a.slot_id in slots[a.anchor_id])
                ))
            ]
        # Even a custom director may only offer one of this client's choices.
        # An invite must be grounded in an actual line from the same local actor.
        speakers = {a.actor_id for a in actions if a.type == "dialogue.say"}
        choices = {option.kind for option in live_stage.invitation_options}
        invitation = next((
            a for a in actions if a.type == "activity.invite"
            and "activity.invite" in (allowed_actions or [])
            and a.actor_id in speakers and a.actor_id not in remote_stage_actor_ids
            and a.kind in choices
        ), None)
        actions = [a for a in actions if a.type != "activity.invite"]
        if invitation is not None:
            actions.insert(0, invitation)
        return StageTurnResult(events=events, actions=actions)

    @staticmethod
    def _validate_bindings(
        session: SceneSession,
        *,
        input_events: list[DialogueInputEvent],
        live_stage: LiveStageContext,
        actor_bindings: list[StageActorBinding],
    ) -> dict[str, StageActorBinding]:
        binding_by_agent: dict[str, StageActorBinding] = {}
        seen_stage_ids: set[str] = set()
        stage_actors = {
            actor.actor_id: actor
            for actor in live_stage.actors
        }
        if len({anchor.id for anchor in live_stage.anchors}) != len(live_stage.anchors):
            raise ValueError("舞台锚点 ID 重复")
        if len(stage_actors) != len(live_stage.actors):
            raise ValueError("舞台角色 ID 重复")
        remote_ids = {actor.actor_id for actor in live_stage.remote_actors}
        if len(remote_ids) != len(live_stage.remote_actors) or remote_ids.intersection(stage_actors):
            raise ValueError("远程舞台角色 ID 冲突")
        for binding in actor_bindings:
            if binding.agent_actor_id in binding_by_agent:
                raise ValueError(f"重复 Agent 角色绑定: {binding.agent_actor_id}")
            if binding.stage_actor_id in seen_stage_ids:
                raise ValueError(f"重复 Stage 角色绑定: {binding.stage_actor_id}")
            if binding.agent_actor_id not in session.characters:
                raise ValueError(f"角色不属于当前会话: {binding.agent_actor_id}")
            stage_actor = stage_actors.get(binding.stage_actor_id)
            if stage_actor is not None:
                if stage_actor.control_owner != "agent":
                    raise ValueError(
                        f"Stage 角色不存在或不受 agent 控制: {binding.stage_actor_id}"
                    )
            else:
                scene_id = (binding.scene_id or "").strip()
                remote_scene_ids = {
                    remote.scene_id
                    for remote in live_stage.remote_actors
                    if remote.actor_id == binding.stage_actor_id
                }
                if (
                    not scene_id
                    or scene_id == live_stage.scene_id
                    or scene_id not in remote_scene_ids
                ):
                    raise ValueError(
                        "缺席 Stage 角色绑定必须有匹配 remote_actors 的其他场景 "
                        f"scene_id: {binding.stage_actor_id}"
                    )
            binding_by_agent[binding.agent_actor_id] = binding
            seen_stage_ids.add(binding.stage_actor_id)

        required_agent_ids: set[str] = set()
        for event in input_events:
            if not event.target_actor_ids:
                required_agent_ids.update(session.character_actor_ids)
            else:
                required_agent_ids.update(event.target_actor_ids)
        unknown = required_agent_ids - set(session.character_actor_ids)
        if unknown:
            raise ValueError(
                f"本轮目标角色不属于当前会话: {', '.join(sorted(unknown))}"
            )
        missing = required_agent_ids - set(binding_by_agent)
        if missing:
            raise ValueError(f"缺少 Stage 角色绑定: {', '.join(sorted(missing))}")
        return binding_by_agent

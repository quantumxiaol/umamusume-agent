"""Public request and response contracts for the browser-owned Stage runtime."""

from __future__ import annotations

from typing import Annotated, Literal, get_args

from pydantic import BaseModel, Field, model_validator

from ..dialogue.models import DialogueInputEvent
from ..director.models import CustomSceneDefinition
from ..input_limits import validate_input_batch


class StageActorBinding(BaseModel):
    agent_actor_id: str
    stage_actor_id: str
    scene_id: str | None = None


class LiveStageActor(BaseModel):
    actor_id: str
    tile: dict[str, int]
    facing: Literal["down", "left", "right", "up"]
    locomotion: Literal["stand", "walk", "idle"]
    control_owner: Literal["player", "agent", "script", "system"]
    following_actor_id: str | None = None
    follow_distance_tiles: int | None = Field(default=None, ge=1, le=4)
    nearby_anchors: list[str] = Field(default_factory=list)


class LiveStageAnchor(BaseModel):
    id: str
    display_name: str = ""
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    available_slots: list[str] = Field(default_factory=list)


class RemoteStageActor(BaseModel):
    actor_id: str
    scene_id: str


class StageTravelDestination(BaseModel):
    scene_id: str
    display_name: str = ""
    spawn_ids: list[str] = Field(default_factory=list)


class LiveStagePortal(BaseModel):
    id: str
    target_scene_id: str
    target_spawn_id: str


InvitationKind = Literal[
    "practice", "picnic", "shopping", "meal", "coffee", "study", "research", "swim",
    "strength", "interview", "review", "prayer", "spectate", "stroll", "visit", "home",
]


class InvitationOption(BaseModel):
    kind: InvitationKind
    operation: Literal["book", "move", "cancel"] = "book"
    summary: str = Field(min_length=1, max_length=180, pattern=r"\S")


class LiveStageContext(BaseModel):
    schema_version: Literal["live_stage.v1"]
    stage_id: str
    scene_id: str
    actors: list[LiveStageActor]
    anchors: list[LiveStageAnchor]
    invitation_options: list[InvitationOption] = Field(default_factory=list, max_length=len(get_args(InvitationKind)))
    activity_paths: list[dict] = Field(default_factory=list)
    portals: list[LiveStagePortal] = Field(default_factory=list)
    remote_actors: list[RemoteStageActor] = Field(default_factory=list)
    travel_destinations: list[StageTravelDestination] = Field(default_factory=list)


StageActionType = Literal[
    "actor.move_to", "actor.travel_to_scene", "actor.approach", "actor.follow",
    "actor.stop_follow", "actor.face", "actor.face_actor", "actor.stop", "dialogue.say", "activity.invite",
]
ACTION_TYPES = get_args(StageActionType)


class ActionResult(BaseModel):
    action_id: str = Field(min_length=1, max_length=128)
    status: Literal["completed", "blocked", "interrupted", "failed", "accepted", "declined"]
    reason: str = Field(default="", max_length=240)


class CreateStageSessionRequest(BaseModel):
    player_character_name: str | None = Field(default=None, min_length=1, max_length=128)
    template_id: str | None = None
    custom_scene: CustomSceneDefinition | None = None
    story_outline: str = ""
    character_names: list[str]
    user_uuid: str | None = None


class RecoverStageSessionRequest(CreateStageSessionRequest):
    """Resume confirmed game facts in a new session, never import model commands."""

    confirmed_context: str = Field(min_length=1, max_length=4000, pattern=r"\S")


class StageTurnRequest(BaseModel):
    client_turn_id: str | None = Field(default=None, max_length=128, pattern=r"^[a-zA-Z0-9._:-]+$")
    world_revision: int | None = Field(default=None, ge=0, strict=True)
    allowed_actions: list[StageActionType] | None = Field(default=None, max_length=len(ACTION_TYPES))
    action_results: list[ActionResult] = Field(default_factory=list, max_length=32)
    session_id: str
    user_uuid: str
    events: list[DialogueInputEvent]
    actor_bindings: list[StageActorBinding]
    live_stage: LiveStageContext
    generate_voice: bool = False

    @model_validator(mode="after")
    def check_input_size(self):
        validate_input_batch([event.content for event in self.events])
        if self.allowed_actions is not None and len(set(self.allowed_actions)) != len(self.allowed_actions):
            raise ValueError("allowed_actions 中有重复动作")
        if len({r.action_id for r in self.action_results}) != len(self.action_results):
            raise ValueError("同一动作只能提交一次回执")
        invitations = self.live_stage.invitation_options
        if len({option.kind for option in invitations}) != len(invitations):
            raise ValueError("同类邀约只能提供一个时间段")
        if "activity.invite" in (self.allowed_actions or []):
            if not self.client_turn_id or self.world_revision is None or not invitations:
                raise ValueError("邀约需要回合 ID、世界版本和可用日程")
            if "dialogue.say" not in self.allowed_actions or len(self.actor_bindings) != 1:
                raise ValueError("邀约仅适用于一对一交谈")
        if not self.events and not self.action_results:
            raise ValueError("至少需要一条事件或动作回执")
        return self


class StageMoveAction(BaseModel):
    type: Literal["actor.move_to"]
    actor_id: str
    anchor_id: str
    slot_id: str | None = None


class StageFaceAction(BaseModel):
    type: Literal["actor.face"]
    actor_id: str
    facing: Literal["down", "left", "right", "up"]


class StageFaceActorAction(BaseModel):
    type: Literal["actor.face_actor"]
    actor_id: str
    target_actor_id: str


class StageApproachAction(BaseModel):
    type: Literal["actor.approach"]
    actor_id: str
    target_actor_id: str
    distance_tiles: int = Field(default=1, ge=1, le=4)


class StageFollowAction(BaseModel):
    type: Literal["actor.follow"]
    actor_id: str
    target_actor_id: str
    distance_tiles: int = Field(default=2, ge=1, le=4)


class StageStopFollowAction(BaseModel):
    type: Literal["actor.stop_follow"]
    actor_id: str


class StageStopAction(BaseModel):
    type: Literal["actor.stop"]
    actor_id: str


class StageTravelAction(BaseModel):
    type: Literal["actor.travel_to_scene"]
    actor_id: str
    target_scene_id: str
    target_spawn_id: str | None = None


class StageInviteAction(BaseModel):
    type: Literal["activity.invite"]
    actor_id: str
    kind: InvitationKind


class StageDialogueAction(BaseModel):
    type: Literal["dialogue.say"]
    actor_id: str
    text: str


AgentStageAction = Annotated[
    StageMoveAction
    | StageFaceAction
    | StageFaceActorAction
    | StageApproachAction
    | StageFollowAction
    | StageStopFollowAction
    | StageStopAction
    | StageTravelAction
    | StageDialogueAction
    | StageInviteAction,
    Field(discriminator="type"),
]

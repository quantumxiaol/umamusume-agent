"""Stage-only turn ordering, retries and browser execution receipts."""

from __future__ import annotations

import asyncio
import hashlib
from collections import OrderedDict
from collections.abc import Callable
from copy import copy
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import uuid4

from ..dialogue.models import DialogueInputEvent
from ..director.history import SceneHistoryWriter
from ..director.session import SceneSession
from ..input_limits import validate_input_batch
from .models import StageTurnRequest
from .service import StageSceneService

REPLAY_LIMIT = 16
PENDING_LIMIT = 64


class StageConflict(ValueError):
    """The caller needs a fresh snapshot, not an automatic generation retry."""


class _HistoryBuffer:
    """Do not append a partial turn if either the character or director fails."""

    def __init__(self):
        self.records: list[dict] = []
        self.strict = False
        self.callbacks: list[Callable[[], None]] = []

    def append(self, payload: dict, *, strict: bool = False) -> None:
        self.records.append(payload)
        self.strict = self.strict or strict

    def after_commit(self, callback: Callable[[], None]) -> None:
        self.callbacks.append(callback)

    def commit(self, writer: SceneHistoryWriter) -> None:
        writer.append_many(self.records, strict=self.strict)
        for callback in self.callbacks:
            callback()


def _draft(session: SceneSession, history: _HistoryBuffer) -> SceneSession:
    # Stage generation is append-only. Share existing immutable messages and events.
    draft = copy(session)
    draft.lock = asyncio.Lock()
    draft.timeline = copy(session.timeline)
    draft.timeline.events = list(session.timeline.events)
    draft.director_thread = replace(
        session.director_thread, messages=list(session.director_thread.messages),
    )
    draft.actor_threads = {
        key: replace(thread, messages=list(thread.messages))
        for key, thread in session.actor_threads.items()
    }
    draft.checkpoints = list(session.checkpoints)
    draft.history = history
    return draft


@dataclass(frozen=True)
class _PendingAction:
    action: dict
    stage_id: str
    agent_actor_id: str
    target: str
    operation: str = ""


@dataclass
class TurnLedger:
    """Owned by one live Stage session. The session lock also serializes retries."""

    revision: int | None = None
    pending: OrderedDict[str, _PendingAction] = field(default_factory=OrderedDict)
    replies: OrderedDict[str, tuple[bytes, dict]] = field(default_factory=OrderedDict)

    def _events(
        self, session: SceneSession, request: StageTurnRequest, bindings: dict[str, str],
    ) -> list[DialogueInputEvent]:
        if not request.action_results:
            return request.events
        lines, targets = [], []
        for receipt in request.action_results:
            pending = self.pending.get(receipt.action_id)
            if pending is None:
                raise StageConflict("动作不存在、已回执或已过期")
            action = pending.action
            if (pending.stage_id != request.live_stage.stage_id
                    or bindings.get(action["actor_id"]) != pending.agent_actor_id):
                raise StageConflict("动作与当前舞台或角色绑定不匹配")
            invite = action["type"] == "activity.invite"
            if (receipt.status in {"accepted", "declined"} and not invite) or (
                invite and receipt.status == "completed"
            ):
                raise StageConflict("邀约确认与动作执行回执不能混用")
            targets.append(pending.agent_actor_id)
            actor = session.characters[pending.agent_actor_id].name_zh
            outcome = {
                "completed": "已完成", "blocked": "被阻挡",
                "interrupted": "已中断", "failed": "失败",
                "accepted": "玩家已接受邀约，活动尚未完成", "declined": "玩家已婉拒邀约",
            }[receipt.status]
            if invite and pending.operation in {"move", "cancel"}:
                choice = "改约" if pending.operation == "move" else "取消约定"
                if receipt.status == "accepted":
                    outcome = f"玩家已确认{choice}"
                elif receipt.status == "declined":
                    outcome = "玩家选择保留原来的安排"
            line = f"{actor} {action['type']} {pending.target} {outcome}"
            if receipt.reason:
                line += f"（{receipt.reason}）"
            lines.append(line)
        # A single narrator event is visible to the director and character threads.
        return [
            DialogueInputEvent(
                event_type="scene_event", content="游戏动作回执\n" + "\n".join(lines),
                target_actor_ids=list(dict.fromkeys(targets)),
            ),
            *request.events,
        ]

    async def turn(
        self, session: SceneSession, service: StageSceneService, request: StageTurnRequest,
    ) -> dict[str, Any]:
        key = request.client_turn_id
        digest = hashlib.sha256(request.model_dump_json().encode()).digest() if key else b""
        async with session.lock:
            if key and key in self.replies:
                original, response = self.replies[key]
                if digest != original:
                    raise StageConflict("client_turn_id 已用于不同的回合内容")
                return response
            revision = request.world_revision
            if revision is not None and self.revision is not None and revision < self.revision:
                raise StageConflict("world_revision 落后于已确认的世界状态")

            bindings = {b.stage_actor_id: b.agent_actor_id for b in request.actor_bindings}
            events = self._events(session, request, bindings)
            validate_input_batch([e.content for e in events])
            history = _HistoryBuffer()
            draft = _draft(session, history)
            result = await service.execute_turn(
                draft, events, live_stage=request.live_stage, actor_bindings=request.actor_bindings,
                allowed_actions=request.allowed_actions,
            )
            actions = [a.model_dump(mode="json", exclude_none=True) for a in result.actions]
            response = {
                "schema_version": "agent_stage_turn.v1",
                "session_id": session.session_id,
                "turn_index": draft.turn_index,
                "events": [e.model_dump(mode="json") for e in result.events],
                "stage_actions": actions,
                "scene_state": draft.timeline.state.model_dump(mode="json"),
            }
            if revision is not None:
                response["world_revision"] = revision
            issued = {}
            if key:
                response["client_turn_id"] = key
                # Resolve labels now. A receipt may arrive after moving to a different scene.
                labels = {a.id: a.display_name for a in request.live_stage.anchors}
                offers = {o.kind: o for o in request.live_stage.invitation_options}
                for action in actions:
                    if action["type"] == "dialogue.say":
                        continue
                    action["action_id"] = uuid4().hex
                    target = (labels.get(action.get("anchor_id")) or action.get("anchor_id")
                              or action.get("target_scene_id") or action.get("target_actor_id")
                              or action.get("facing") or "")
                    operation = ""
                    if action["type"] == "activity.invite":
                        option = offers[action["kind"]]
                        target, operation = option.summary, option.operation
                    issued[action["action_id"]] = _PendingAction(
                        action, request.live_stage.stage_id, bindings[action["actor_id"]], target, operation,
                    )

            # Publish after all awaited work has succeeded, including the director call.
            history.commit(session.history)
            session.timeline = draft.timeline
            session.director_thread = draft.director_thread
            session.actor_threads = draft.actor_threads
            session.turn_index = draft.turn_index
            session.checkpoint = draft.checkpoint
            session.checkpoints = draft.checkpoints
            session.touch()
            if revision is not None:
                self.revision = revision
            for receipt in request.action_results:
                del self.pending[receipt.action_id]
            if key:
                self.pending.update(issued)
                while len(self.pending) > PENDING_LIMIT:
                    self.pending.popitem(last=False)
                self.replies[key] = (digest, response)
                if len(self.replies) > REPLAY_LIMIT:
                    self.replies.popitem(last=False)
            return response

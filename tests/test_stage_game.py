"""Exercise the actual Stage HTTP stack with only model generation stubbed."""

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from tests.server_support import AUTH_A, AUTH_B, USER_A, USER_B, test_settings as make_settings
from tests.test_dialogue_routes import _FakeLlmClient
from tests.test_director_service import _FakeJsonRuntime
from umamusume_agent.character.model import CharacterConfig, VoiceConfig
from umamusume_agent.dialogue.protocol import StructuredReply
from umamusume_agent.director.models import (
    DirectorFaceAction,
    DirectorMoveAction,
    DirectorPlan,
    DirectorSpeakerPlan,
)
from umamusume_agent.server.app import create_app
from umamusume_agent.server.services import build_services


def _actor(name, owner):
    return {
        "actor_id": name, "control_owner": owner, "tile": {"x": 5, "y": 6},
        "facing": "down", "locomotion": "idle",
    }


def _turn(session_id, **overrides):
    return {
        "session_id": session_id, "user_uuid": USER_A,
        "events": [{"content": "去长椅那边吧。"}],
        "actor_bindings": [{"agent_actor_id": "uma_suzuka", "stage_actor_id": "suzuka"}],
        "live_stage": {
            "schema_version": "live_stage.v1", "stage_id": "tracen", "scene_id": "main_lobby",
            "actors": [_actor("special-week", "player"), _actor("suzuka", "agent")],
            "anchors": [{"id": "bench", "display_name": "大厅长椅", "available_slots": ["left"]}],
        },
        **overrides,
    }


class StageGameTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = make_settings(
            Path(tmp.name), DIRECTOR_ROLE_REINJECTION_INTERVAL_REPLIES=1,
            DIRECTOR_COMPACTION_ENABLED=False,
        )
        self.cards = {
            name: CharacterConfig(
                id="uma_" + key, name_zh=name, name_en=key, name_jp=name,
                system_prompt=f"你是{name}。", voice_config=VoiceConfig(no_voice=True),
            )
            for key, name in [("suzuka", "无声铃鹿"), ("special", "特别周"), ("teio", "东海帝皇")]
        }
        services = self.services = build_services(
            settings=settings,
            character_manager=SimpleNamespace(load_character=AsyncMock(side_effect=self.cards.__getitem__)),
            tts_client=object(), llm_client=_FakeLlmClient('{"action":"无","dialogue":"收到。"}'),
        )
        self.reply = services.character_runtime.generate_reply = AsyncMock(
            return_value=StructuredReply(dialogue="好呀。"),
        )
        self.plan = services.stage_director_service.director_runtime.generate_plan = AsyncMock(
            return_value=DirectorPlan(stage_actions=[
                DirectorMoveAction(type="actor.move_to", actor_id="suzuka", anchor_id="bench"),
                DirectorFaceAction(type="actor.face", actor_id="suzuka", facing="right"),
            ])
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(services=services)),
            base_url="http://testserver", headers=AUTH_A,
        )
        self.addAsyncCleanup(self.client.aclose)
        self.scene = {
            "character_names": ["无声铃鹿"],
            "custom_scene": {"name": "主楼大厅", "initial_state": {"location": "主楼大厅"}},
        }

    async def post(self, url, body, expected=200, headers=AUTH_A):
        response = await self.client.post(url, json=body, headers=headers)
        self.assertEqual(response.status_code, expected, response.text)
        return response.json()

    async def start(self, **overrides):
        result = await self.post("/stage/sessions", {
            **self.scene, "player_character_name": "特别周", **overrides,
        })
        return result["session_id"]

    async def snapshot(self, sid):
        result = await self.client.get(f"/stage/sessions/{sid}")
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    async def test_letter_is_text_only_and_creates_no_session(self):
        data = {"recipient": "无声铃鹿", "sender": "特别周", "topic": "日常问候",
                "body": "明天见！", "gift": "粉玫瑰", "memory": "在花坛旁散步"}
        self.reply.return_value = StructuredReply(dialogue="收到了。", action="跑去操场")
        capabilities = (await self.client.get("/stage/capabilities")).json()
        self.assertEqual(capabilities["letter_reply"], 1)
        self.assertEqual(await self.post("/stage/letter", data), {"text": "收到了。"})
        self.assertFalse(self.services.stage_sessions)
        self.reply.assert_awaited_once()
        self.plan.assert_not_awaited()
        messages = self.reply.await_args.args[0].messages
        self.assertEqual(json.loads(messages[-1]["content"]), data)
        self.assertNotIn("明天见！", messages[0]["content"])
        for bad in ({"body": " "}, {"body": "信" * 101}, {"recipient": "../x"}, {"actions": []}):
            await self.post("/stage/letter", {**data, **bad}, expected=422)
        self.reply.assert_awaited_once()

    async def test_student_identity_is_canonical_and_not_schedulable(self):
        original = self.cards["无声铃鹿"].get_system_prompt()
        sid = await self.start()
        player = (await self.snapshot(sid))["player"]
        self.assertEqual(player["actor_id"], "player")
        self.assertEqual(player["character_id"], "uma_special")
        self.assertEqual(player["actor_type"], "umamusume")
        self.assertEqual(player["display_name"], "特别周")
        body = _turn(sid)
        body["events"][0]["speaker"] = {
            "actor_id": "player", "display_name": "训练员", "actor_type": "trainer",
        }
        first = await self.post("/stage/turn", body)
        self.assertEqual(first["events"][0]["actor"], player)
        director = self.plan.await_args.args[0][0]["content"]
        self.assertIn('"schedulable_actor_ids":["uma_suzuka"]', director)
        self.assertIn("特别周", director)
        await self.post("/stage/turn", _turn(sid))
        messages = self.reply.await_args.args[0].messages
        first_reply = self.reply.await_args_list[0].args[0].messages
        first_plan = self.plan.await_args_list[0].args[0]
        self.assertEqual(messages[:len(first_reply)], first_reply)
        self.assertEqual(self.plan.await_args.args[0][:len(first_plan)], first_plan)
        self.assertIn("特别周", messages[0]["content"])
        packet = json.loads(messages[-1]["content"])
        self.assertIn("特别周", packet["director_instruction_for_this_reply"]["intent"])
        self.assertIn("玩家", packet["backend_reminder"])
        self.assertNotIn("不要替训练员", packet["backend_reminder"])
        self.assertEqual(self.cards["无声铃鹿"].get_system_prompt(), original)
        await self.post("/stage/sessions", {**self.scene, "player_character_name": "无声铃鹿"}, 400)

    async def test_legacy_trainer_and_director_histories_are_separate(self):
        stage = await self.post("/stage/sessions", self.scene)
        sid = stage["session_id"]
        self.assertEqual(stage["player"]["actor_type"], "trainer")
        turn = await self.post("/stage/turn", _turn(sid))
        self.assertNotIn("client_turn_id", turn)
        self.assertNotIn("world_revision", turn)
        self.assertFalse(any("action_id" in action for action in turn["stage_actions"]))
        self.assertEqual(turn["stage_actions"][-1]["type"], "dialogue.say")
        self.assertEqual((await self.client.get("/director/history")).json()["scenes"], [])
        normal = await self.post("/director/sessions", self.scene)
        self.assertEqual(normal["player"], stage["player"])
        other = normal["session_id"]
        self.assertEqual((await self.client.get(f"/director/sessions/{sid}")).status_code, 404)
        self.assertEqual((await self.client.get(f"/stage/sessions/{other}")).status_code, 404)
        thread = self.services.director_sessions[USER_A, other].actor_threads["uma_suzuka"]
        self.assertIn("不要替训练员", thread.messages[0]["content"])
        self.assertNotIn("游戏回传", thread.messages[0]["content"])

    async def test_custom_scene_system_prefix_is_independent_of_generated_ids_and_clock(self):
        sessions = []
        for clock in ("08:10", "08:15"):
            sid = await self.start(custom_scene={
                "name": "大厅", "initial_state": {"location": "大厅", "time": clock},
                "opening_narration": "铃声响起。",
            })
            sessions.append(self.services.stage_sessions[USER_A, sid])
            body = _turn(sid)
            body["live_stage"]["activity_paths"] = [{"path": "client-only-path"}]
            await self.post("/stage/turn", body)
            for messages in (self.reply.await_args.args[0].messages, self.plan.await_args.args[0]):
                packet = json.loads(messages[-1]["content"])
                self.assertEqual(packet["current_scene_state"]["time"], clock)
                self.assertIn("铃声响起", messages[-1]["content"])
                self.assertNotIn("client-only-path", messages[-1]["content"])
        first, second = sessions
        self.assertNotEqual(first.template.template_id, second.template.template_id)
        self.assertEqual(first.director_thread.messages[0], second.director_thread.messages[0])
        self.assertEqual(first.actor_threads["uma_suzuka"].messages[0], second.actor_threads["uma_suzuka"].messages[0])

    async def test_one_binding_in_a_larger_cast_uses_the_bound_speakers_actual_reply(self):
        sid = await self.start(character_names=["无声铃鹿", "东海帝皇"])
        body = _turn(sid, client_turn_id="one", world_revision=1,
                     events=[{"content": "要一起吃饭吗？", "target_actor_ids": ["uma_teio"]}],
                     actor_bindings=[{"agent_actor_id": "uma_teio", "stage_actor_id": "teio"}],
                     allowed_actions=["dialogue.say", "activity.invite"])
        body["live_stage"]["actors"][1] = _actor("teio", "agent")
        body["live_stage"]["invitation_options"] = [{"kind": "meal", "summary": "今天在食堂吃饭"}]
        self.plan.return_value = DirectorPlan(stage_actions=[
            {"type": "activity.invite", "actor_id": "teio", "kind": "meal"},
        ])
        result = await self.post("/stage/turn", body)
        self.assertFalse(self.plan.await_args.kwargs["require_speaker"])
        self.assertEqual(self.plan.await_args.kwargs["allowed_actor_ids"], {"uma_teio"})
        self.assertIn("东海帝皇回应", self.plan.await_args.args[0][-1]["content"])
        self.assertIn("好呀。", self.plan.await_args.args[0][-1]["content"])
        self.assertEqual([a["type"] for a in result["stage_actions"]], ["activity.invite", "dialogue.say"])

    async def test_concurrent_retry_executes_once_and_old_revision_is_echoed(self):
        caps = (await self.client.get("/stage/capabilities")).json()
        for key in ("player_character", "world_revision", "client_turn_id", "allowed_actions",
                    "action_results", "session_recovery"):
            self.assertEqual(caps[key], 1)
        sid = await self.start()
        request = _turn(sid, client_turn_id="talk.1", world_revision=10,
                        allowed_actions=["actor.move_to", "dialogue.say"])
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            started.set()
            await release.wait()
            return self.plan.return_value

        self.plan.side_effect = delayed
        first = asyncio.create_task(self.post("/stage/turn", request))
        await asyncio.wait_for(started.wait(), 3)
        retry = asyncio.create_task(self.post("/stage/turn", request))
        try:
            # The client leaves the lobby before generation finishes. The last committed
            # snapshot is still readable, and the old proposal must carry revision 10.
            self.assertEqual((await self.snapshot(sid))["events"], [])
        finally:
            release.set()
        one, two = await asyncio.gather(first, retry)
        self.assertEqual(one, two)
        self.plan.assert_awaited_once()
        self.reply.assert_awaited_once()
        self.assertEqual(one["client_turn_id"], "talk.1")
        self.assertEqual(one["world_revision"], 10)
        move, say = one["stage_actions"]
        self.assertEqual(move["type"], "actor.move_to")
        self.assertEqual(say["type"], "dialogue.say")
        self.assertNotIn("action_id", say)
        self.assertEqual((await self.snapshot(sid))["pending_actions"], [move])
        await self.post("/stage/turn", {**request, "world_revision": 11}, 409)
        await self.post("/stage/turn", _turn(sid, world_revision=9), 409)
        next_turn = _turn(sid, client_turn_id="talk.2", world_revision=11, allowed_actions=[],
                          action_results=[{"action_id": move["action_id"], "status": "interrupted",
                                           "reason": "玩家已经离开大厅"}], events=[])
        next_turn["live_stage"].update(
            scene_id="goddess_plaza", anchors=[], actors=[_actor("special-week", "player")],
            remote_actors=[{"actor_id": "suzuka", "scene_id": "main_lobby"}],
        )
        next_turn["actor_bindings"][0]["scene_id"] = "main_lobby"
        result = await self.post("/stage/turn", next_turn)
        self.assertEqual(result["turn_index"], 2)
        self.assertEqual(result["stage_actions"], [])
        self.assertIn("已中断", result["events"][0]["content"])
        self.assertIn("无声铃鹿", result["events"][0]["content"])
        self.assertIn("大厅长椅", result["events"][0]["content"])
        self.assertEqual(result["events"][0]["actor"]["actor_id"], "narrator")
        self.assertIn("玩家已经离开大厅", self.reply.await_args.args[0].messages[-1]["content"])
        self.assertEqual((await self.snapshot(sid))["pending_actions"], [])
        self.assertEqual(await self.post("/stage/turn", next_turn), result)
        self.assertEqual(await self.post("/stage/turn", request), one)
        await self.post("/stage/turn", {**next_turn, "client_turn_id": "reused"}, 409)
        speech = await self.post("/stage/turn", _turn(sid, allowed_actions=["dialogue.say"]))
        self.assertEqual([a["type"] for a in speech["stage_actions"]], ["dialogue.say"])
        self.plan.assert_awaited_once()
        await self.post("/stage/turn", _turn(sid, events=[{"content": "回来啦。"}]))
        self.assertEqual(self.plan.await_count, 2)
        packet = json.loads(self.plan.await_args.args[0][-1]["content"])
        self.assertIn("玩家已经离开大厅", str(packet["prior_events"]))
        self.assertNotIn("玩家已经离开大厅", str(packet["new_events"]))
        self.assertIn("回来啦。", str(packet["new_events"]))
        self.assertIsNone(packet["live_stage_patch"]["allowed_actions"])

    async def test_parse_failure_preserves_receipts_and_allows_retry_without_a_second_plan(self):
        sid = await self.start()
        first = await self.post("/stage/turn", _turn(sid, client_turn_id="one", world_revision=1,
                                                      allowed_actions=["actor.move_to"]))
        move, = first["stage_actions"]
        body = _turn(sid, client_turn_id="two", world_revision=2,
                     action_results=[{"action_id": move["action_id"], "status": "completed"}])
        session = self.services.stage_sessions[USER_A, sid]
        original = session.history_file.read_bytes()
        self.reply.side_effect = [StructuredReply(dialogue="系统占位", source_format="parse_error"),
                                  StructuredReply(dialogue="已经到了。")]
        await self.post("/stage/turn", body, 502)
        self.plan.assert_awaited_once()
        before = await self.snapshot(sid)
        self.assertEqual(before["world_revision"], 1)
        self.assertEqual(before["pending_actions"], [move])
        self.assertEqual(session.history_file.read_bytes(), original)
        retry = await self.post("/stage/turn", body)
        self.assertEqual(retry["turn_index"], 2)
        self.assertEqual(retry, await self.post("/stage/turn", body))
        self.assertNotIn("系统占位", str(self.reply.await_args.args[0].messages))
        self.assertNotIn("系统占位", session.history_file.read_text())

    async def test_second_speaker_parse_failure_rolls_back_both_speakers_and_plan(self):
        sid = await self.start(character_names=["无声铃鹿", "东海帝皇"])
        body = _turn(sid, client_turn_id="pair")
        body["actor_bindings"].append({"agent_actor_id": "uma_teio", "stage_actor_id": "teio"})
        body["live_stage"]["actors"].append(_actor("teio", "agent"))
        self.plan.return_value = DirectorPlan(speakers=[
            DirectorSpeakerPlan(actor_id=actor, intent="回应问候") for actor in ("uma_suzuka", "uma_teio")
        ])
        self.reply.side_effect = [StructuredReply(dialogue="你好"), StructuredReply(source_format="parse_error", dialogue="错误")]
        await self.post("/stage/turn", body, 502)
        session = self.services.stage_sessions[USER_A, sid]
        self.assertEqual(session.turn_index, 0)
        self.assertEqual(session.timeline.events, [])
        for thread in (session.director_thread, *session.actor_threads.values()):
            self.assertEqual(len(thread.messages), 1)
        self.reply.side_effect = None
        self.assertEqual((await self.post("/stage/turn", body))["turn_index"], 1)

    async def test_failure_does_not_commit_partial_history_or_consume_retry(self):
        sid = await self.start()
        session = self.services.stage_sessions[USER_A, sid]
        original = session.history_file.read_bytes()
        request = _turn(sid, client_turn_id="turn-1", world_revision=8)
        self.plan.side_effect = RuntimeError("private upstream failure")
        failure = await self.post("/stage/turn", request, 500)
        self.assertNotIn("private", failure["detail"])
        self.assertEqual(session.history_file.read_bytes(), original)
        self.assertEqual(session.actor_threads["uma_suzuka"].reply_count, 0)
        self.assertEqual((await self.snapshot(sid))["turn_index"], 0)
        self.plan.side_effect = None
        result = await self.post("/stage/turn", request)
        self.assertEqual(result["turn_index"], 1)
        self.assertEqual(len((await self.snapshot(sid))["events"]), 2)

    async def test_compaction_draft_survives_model_and_history_failures_until_commit(self):
        sid = await self.start()
        session = self.services.stage_sessions[USER_A, sid]
        compactor = self.services.stage_director_service.compactor
        settings = compactor.settings
        settings.DIRECTOR_ROLE_REINJECTION_INTERVAL_REPLIES = 25
        for i in range(6):
            await self.post("/stage/turn", _turn(sid, events=[{"content": f"第{i}轮" + "训练场见。" * 600}]))
        original = session.history_file.read_bytes()
        settings.DIRECTOR_COMPACTION_TRIGGER_TOKENS = 24000
        settings.DIRECTOR_COMPACTION_TARGET_TOKENS = 18000
        settings.DIRECTOR_COMPACTION_MEMORY_TOKENS = 1000
        settings.DIRECTOR_COMPACTION_KEEP_TURNS = 1
        settings.DIRECTOR_COMPACTION_ENABLED = True
        summarize = compactor.runtime.summarize = AsyncMock(return_value="约好在训练场见面。")
        draft = session.history_file.with_suffix(".compaction.json")
        body = _turn(sid, client_turn_id="compacted")
        self.plan.side_effect = RuntimeError("model unavailable")
        await self.post("/stage/turn", body, 500)
        self.assertTrue(draft.is_file())
        self.assertIsNone(session.checkpoint)
        self.plan.side_effect = None
        with patch("umamusume_agent.director.history.os.fsync", side_effect=OSError("disk full")):
            await self.post("/stage/turn", body, 500)
        self.assertEqual(session.history_file.read_bytes(), original)
        self.assertTrue(draft.is_file())
        self.assertEqual(session.turn_index, 6)
        result = await self.post("/stage/turn", body)
        self.assertEqual(result["turn_index"], 7)
        self.assertIn("约好在训练场见面", session.checkpoint.summary)
        self.assertFalse(draft.exists())
        summarize.assert_awaited_once()

    async def test_unsupported_actions_do_not_use_the_runtime_budget(self):
        sid = await self.start()
        runtime = self.services.stage_director_service.director_runtime
        del runtime.generate_plan  # Exercise the real parser, sanitizer and prompt history.
        runtime.max_stage_actions = 1
        runtime.json_runtime = _FakeJsonRuntime([json.dumps({"stage_actions": [
            {"type": "actor.stop", "actor_id": "suzuka"},
            {"type": "actor.face", "actor_id": "special-week", "facing": "up"},
            {"type": "actor.face", "actor_id": "suzuka", "facing": "right"},
        ]})])
        result = await self.post("/stage/turn", _turn(sid, allowed_actions=["actor.face"]))
        self.assertEqual(result["stage_actions"], [
            {"type": "actor.face", "actor_id": "suzuka", "facing": "right"},
        ])
        thread = self.services.stage_sessions[USER_A, sid].director_thread
        self.assertNotIn("actor.stop", thread.messages[-1]["content"])

    async def test_validation_and_receipts_are_session_scoped(self):
        sid = await self.start()
        for extra in ({"allowed_actions": ["give.gold"]}, {"allowed_actions": ["actor.face"] * 2},
                      {"world_revision": -1}, {"client_turn_id": ""}, {"events": []}):
            await self.post("/stage/turn", _turn(sid, **extra), 422)
        for extra_actor in (_actor("duplicate", "player"), _actor("suzuka", "script")):
            bad = _turn(sid)
            bad["live_stage"]["actors"].append(extra_actor)
            await self.post("/stage/turn", bad, 400)
        await self.post("/stage/turn", _turn(sid, actor_bindings=[], events=[
            {"content": "你好", "target_actor_ids": []},
        ]), 400)
        self.reply.assert_not_awaited()
        proposal = await self.post("/stage/turn", _turn(sid, client_turn_id="talk", allowed_actions=["actor.face"]))
        action, = proposal["stage_actions"]
        receipt = {"action_id": action["action_id"], "status": "completed"}
        await self.post("/stage/turn", _turn(await self.start(), action_results=[receipt]), 409)
        await self.post("/stage/turn", _turn(sid, action_results=[receipt, receipt]), 422)
        self.plan.side_effect = RuntimeError()
        await self.post("/stage/turn", _turn(sid, action_results=[receipt]), 500)
        self.assertEqual((await self.snapshot(sid))["pending_actions"], [action])
        self.plan.side_effect = None
        result = await self.post("/stage/turn", _turn(sid, action_results=[receipt]))
        self.assertIn("已完成", result["events"][0]["content"])
        self.assertEqual(result["events"][1]["event_type"], "dialogue")

    async def test_recovery_only_carries_confirmed_facts_and_rechecks_owner(self):
        sid = await self.start()
        await self.post("/stage/turn", _turn(sid, client_turn_id="id"))
        url = f"/stage/sessions/{sid}"
        self.assertEqual((await self.client.get(url, headers=AUTH_B)).status_code, 404)
        await self.post("/stage/turn", _turn(sid, user_uuid=USER_B), 404, AUTH_B)
        self.services.stage_sessions[USER_A, sid].last_active_at = datetime.now() - timedelta(days=30)
        self.assertEqual((await self.client.get(url)).status_code, 404)
        body = {**self.scene, "player_character_name": "特别周", "confirmed_context": "上周一起训练。",
                "user_uuid": USER_A}
        await self.post("/stage/sessions/recover", body, 404, AUTH_B)
        await self.post("/stage/sessions/recover", {**body, "confirmed_context": "   "}, 422)
        new = await self.post("/stage/sessions/recover", body)
        self.assertNotEqual(new["session_id"], sid)
        self.assertEqual(new["pending_actions"], [])
        self.assertEqual(new["turn_index"], 0)
        self.assertEqual(len(new["events"]), 1)
        self.assertIn("上周一起训练", new["events"][0]["content"])
        await self.post("/stage/turn", _turn(new["session_id"]))
        self.assertIn("上周一起训练", self.reply.await_args.args[0].messages[-1]["content"])

    async def test_stage_invites_use_the_offered_slot_and_need_player_confirmation(self):
        caps = (await self.client.get("/stage/capabilities")).json()
        self.assertEqual(caps["activity_invites"], 1)
        self.assertIn("activity.invite", caps["action_types"])
        sid = await self.start()
        runtime = self.services.stage_director_service.director_runtime
        del runtime.generate_plan
        invite = {"type": "activity.invite", "actor_id": "suzuka", "kind": "picnic"}
        runtime.json_runtime = _FakeJsonRuntime([
            json.dumps({"stage_actions": [
                {**invite, "kind": "shopping"}, {**invite, "actor_id": "special-week"},
                {**invite, "day": 999, "coins": 4000}, invite,
            ]}),
            json.dumps({"stage_actions": [invite]}),
        ])
        request = _turn(sid, client_turn_id="ask", world_revision=4,
                        allowed_actions=["activity.invite", "dialogue.say"])
        option = {"kind": "picnic", "summary": "周六 10 点在公园野餐"}
        request["live_stage"]["invitation_options"] = [option]
        first = await self.post("/stage/turn", request)
        self.assertEqual(await self.post("/stage/turn", request), first)
        offer, say = first["stage_actions"]
        self.assertEqual(say["type"], "dialogue.say")
        action_id = offer["action_id"]
        self.assertEqual(offer, {**invite, "action_id": action_id})
        self.assertEqual((await self.snapshot(sid))["pending_actions"], [offer])
        self.assertIn(option["summary"], runtime.json_runtime.calls[0][0][-1]["content"])
        follow = _turn(sid, client_turn_id="confirm", world_revision=5,
                       action_results=[{"action_id": action_id, "status": "completed"}])
        await self.post("/stage/turn", follow, 409)
        follow["action_results"][0]["status"] = "accepted"
        second = await self.post("/stage/turn", follow)
        self.assertEqual(len(second["stage_actions"]), 1)
        self.assertEqual(second["stage_actions"][0]["type"], "dialogue.say")
        self.assertIn("玩家已接受邀约", second["events"][0]["content"])
        self.assertIn(option["summary"], self.reply.await_args.args[0].messages[-1]["content"])
        self.assertEqual((await self.snapshot(sid))["pending_actions"], [])
        await self.post("/stage/turn", {**follow, "client_turn_id": "replay"}, 409)

    async def test_follow_and_stop_share_the_players_stage_identity_and_action_receipts(self):
        caps = (await self.client.get("/stage/capabilities")).json()
        self.assertTrue({"actor.follow", "actor.stop_follow"}.issubset(caps["action_types"]))
        sid = await self.start()
        runtime = self.services.stage_director_service.director_runtime
        del runtime.generate_plan
        follow = {"type": "actor.follow", "actor_id": "suzuka",
                  "target_actor_id": "special-week", "distance_tiles": 2}
        stop = {"type": "actor.stop_follow", "actor_id": "suzuka"}
        runtime.json_runtime = _FakeJsonRuntime([
            json.dumps({"stage_actions": [follow]}), json.dumps({"stage_actions": [stop]}),
        ])
        request = _turn(sid, client_turn_id="walk", world_revision=1,
                        allowed_actions=["actor.follow", "dialogue.say"])
        request["events"][0]["content"] = "跟我走吧。"
        result = await self.post("/stage/turn", request)
        first = result["stage_actions"][0]
        self.assertEqual(first, {**follow, "action_id": first["action_id"]})
        request.update(client_turn_id="end", world_revision=2,
                       allowed_actions=["actor.stop_follow", "dialogue.say"],
                       action_results=[{"action_id": first["action_id"], "status": "completed"}])
        request["events"][0]["content"] = "就到这里吧。"
        request["live_stage"]["actors"][1].update(
            following_actor_id="special-week", follow_distance_tiles=2,
        )
        result = await self.post("/stage/turn", request)
        self.assertIn("已完成", result["events"][0]["content"])
        last = result["stage_actions"][0]
        self.assertEqual(last, {**stop, "action_id": last["action_id"]})
        self.assertEqual((await self.snapshot(sid))["pending_actions"], [last])

    async def test_invitation_and_follow_share_one_confirmation_and_preserve_the_action_budget(self):
        sid = await self.start()
        runtime = self.services.stage_director_service.director_runtime
        del runtime.generate_plan
        runtime.max_stage_actions = 2
        invite = {"type": "activity.invite", "actor_id": "suzuka", "kind": "meal"}
        follow = {"type": "actor.follow", "actor_id": "suzuka", "target_actor_id": "special-week"}
        face = {"type": "actor.face", "actor_id": "suzuka", "facing": "left"}
        for first, second in [(invite, follow), (follow, invite)]:
            runtime.json_runtime = _FakeJsonRuntime([json.dumps({"stage_actions": [
                {**invite, "kind": "shopping"}, first, second, face,
            ]})])
            body = _turn(sid, client_turn_id=first["type"], world_revision=1,
                         allowed_actions=["activity.invite", "actor.follow", "actor.face", "dialogue.say"])
            body["live_stage"]["invitation_options"] = [{"kind": "meal", "summary": "在食堂吃饭"}]
            result = await self.post("/stage/turn", body)
            self.assertEqual([a["type"] for a in result["stage_actions"]], [first["type"], "actor.face", "dialogue.say"])
            plan = self.services.stage_sessions[USER_A, sid].director_thread.messages[-1]
            self.assertNotIn(second["type"], plan["content"])

    async def test_planner_can_cancel_a_meal_without_rebooking_it(self):
        caps = (await self.client.get("/stage/capabilities")).json()
        self.assertEqual(caps["invitation_planner"], 1)
        sid = await self.start()
        runtime = self.services.stage_director_service.director_runtime
        del runtime.generate_plan
        invite = {"type": "activity.invite", "actor_id": "suzuka", "kind": "meal"}
        runtime.json_runtime = _FakeJsonRuntime([
            json.dumps({"stage_actions": [invite]}), json.dumps({"stage_actions": []}),
        ])
        body = _turn(sid, client_turn_id="meal", world_revision=4,
                     allowed_actions=["activity.invite", "dialogue.say"])
        body["live_stage"]["invitation_options"] = [
            {"kind": "meal", "summary": "取消今天中午食堂午餐", "operation": "cancel"},
        ]
        first = await self.post("/stage/turn", body)
        action = first["stage_actions"][0]
        self.assertEqual(action["kind"], "meal")
        self.assertNotIn("operation", action)
        result = await self.post("/stage/turn", _turn(
            sid, client_turn_id="accept", world_revision=5,
            action_results=[{"action_id": action["action_id"], "status": "accepted"}],
        ))
        self.assertIn("玩家已确认取消约定", result["events"][0]["content"])
        body["live_stage"]["invitation_options"][0]["operation"] = "replace_all"
        await self.post("/stage/turn", body, 422)

    async def test_invitation_contract_is_opt_in_and_bound_to_one_partner(self):
        sid = await self.start()
        body = _turn(sid, allowed_actions=["activity.invite", "dialogue.say"])
        await self.post("/stage/turn", body, 422)
        body.update(client_turn_id="a", world_revision=1)
        await self.post("/stage/turn", body, 422)
        opts = [{"kind": "shopping", "summary": "去花店"}]
        body["live_stage"]["invitation_options"] = opts * 2
        await self.post("/stage/turn", body, 422)
        body["live_stage"]["invitation_options"] = opts
        await self.post("/stage/turn", {**body, "actor_bindings": []}, 422)
        self.reply.assert_not_awaited()
        move = (await self.post("/stage/turn", _turn(
            sid, client_turn_id="m", allowed_actions=["actor.move_to"],
        )))["stage_actions"][0]
        await self.post("/stage/turn", _turn(sid, action_results=[
            {"action_id": move["action_id"], "status": "declined"},
        ]), 409)

    async def test_receipt_cannot_be_transferred_to_another_student(self):
        sid = await self.start(character_names=["无声铃鹿", "东海帝皇"])
        body = _turn(sid, client_turn_id="move", allowed_actions=["actor.move_to"])
        body["actor_bindings"].append({"agent_actor_id": "uma_teio", "stage_actor_id": "teio"})
        body["live_stage"]["actors"].append(_actor("teio", "agent"))
        result = await self.post("/stage/turn", body)
        move, = result["stage_actions"]
        body.update(client_turn_id="reply", action_results=[
            {"action_id": move["action_id"], "status": "completed"},
        ])
        body["actor_bindings"][0]["stage_actor_id"] = "teio"
        body["actor_bindings"][1]["stage_actor_id"] = "suzuka"
        await self.post("/stage/turn", body, 409)
        self.assertEqual((await self.snapshot(sid))["pending_actions"], [move])
        self.plan.assert_awaited_once()

    async def test_multi_actor_schedule_excludes_student_player(self):
        sid = await self.start(character_names=["无声铃鹿", "东海帝皇"])
        self.plan.return_value = DirectorPlan(speakers=[
            DirectorSpeakerPlan(actor_id="uma_teio", target_actor_ids=["player"], intent="回应问候"),
        ])
        body = _turn(sid, allowed_actions=["dialogue.say"])
        body["actor_bindings"].append({"agent_actor_id": "uma_teio", "stage_actor_id": "teio"})
        body["live_stage"]["actors"].append(_actor("teio", "agent"))
        result = await self.post("/stage/turn", body)
        self.assertEqual(self.plan.await_args.kwargs["allowed_actor_ids"], {"uma_suzuka", "uma_teio"})
        self.assertEqual(result["stage_actions"], [{"type": "dialogue.say", "actor_id": "teio", "text": "好呀。"}])

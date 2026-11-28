import copy
import tempfile
import unittest
from pathlib import Path

import httpx

from tests.server_support import AUTH_A, AUTH_B, USER_A, USER_B
from fastapi import FastAPI

from umamusume_agent.dialogue.protocol import StructuredReply
from umamusume_agent.director.context import (
    CharacterSceneContextBuilder,
    DirectorContextBuilder,
)
from umamusume_agent.director.service import DirectorService
from umamusume_agent.server.director_routes import create_director_router
from tests.test_director_service import (
    _CharacterManager,
    _FakeCharacterRuntime,
    _FakeDirectorRuntime,
    _Settings,
    _TemplateRepository,
)


class _FakeVoiceService:
    def __init__(self):
        self.calls = []

    async def submit_dialogue(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "requested": True,
            "job_id": f"tts-{kwargs['utterance_id']}",
            "state": "queued",
        }


class DirectorRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.sessions = {}
        self.character_runtime = _FakeCharacterRuntime()
        self.director_runtime = _FakeDirectorRuntime()
        self.voice_service = _FakeVoiceService()
        service = DirectorService(
            character_manager=_CharacterManager(),
            character_runtime=self.character_runtime,
            director_runtime=self.director_runtime,
            template_repository=_TemplateRepository(),
            director_context_builder=DirectorContextBuilder(
                settings=_Settings,
                max_speakers=2,
            ),
            character_context_builder=CharacterSceneContextBuilder(
                settings=_Settings,
            ),
            history_dir=Path(self.temp_dir.name),
            max_participants=3,
        )
        app = FastAPI()
        app.include_router(
            create_director_router(
                service=service,
                sessions=self.sessions,
                session_ttl_seconds=3600,
                voice_service=self.voice_service,
                enable_tts=True,
            )
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver", headers=AUTH_A,
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        self.temp_dir.cleanup()

    async def _create_session(self):
        response = await self.client.post(
            "/director/sessions",
            json={
                "template_id": "test_scene",
                "character_names": ["角色A", "角色B"],
                "user_uuid": USER_A,
            },
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    async def test_create_and_execute_director_turn(self):
        created = await self._create_session()
        self.assertEqual(created["template"]["template_id"], "test_scene")
        self.assertEqual(len(created["participants"]), 3)

        response = await self.client.post(
            "/director/turn",
            json={
                "session_id": created["session_id"],
                "user_uuid": created["user_uuid"],
                "events": [
                    {
                        "content": "你们今天训练得怎么样？",
                        "speaker": {
                            "actor_id": "player",
                            "actor_type": "trainer",
                            "display_name": "训练员"
                        },
                        "event_type": "dialogue"
                    }
                ]
            },
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["turn_index"], 1)
        self.assertEqual(
            [event["event_type"] for event in payload["events"]],
            ["dialogue", "character_reply", "character_reply"],
        )
        self.assertEqual(len(self.director_runtime.calls), 1)
        self.assertEqual(len(self.character_runtime.contexts), 2)

    async def test_tts_only_submits_new_character_dialogue_events(self):
        created = await self._create_session()
        response = await self.client.post(
            "/director/turn",
            json={
                "session_id": created["session_id"],
                "user_uuid": created["user_uuid"],
                "generate_voice": True,
                "events": [
                    {
                        "content": "夜幕降临，告诉我今天训练得怎么样。",
                        "speaker": {
                            "actor_id": "narrator",
                            "actor_type": "narrator",
                            "display_name": "环境",
                        },
                        "event_type": "scene_event",
                    }
                ],
            },
        )

        self.assertEqual(response.status_code, 200)
        events = response.json()["events"]
        input_events = [
            event for event in events
            if event["event_type"] != "character_reply"
        ]
        character_events = [
            event for event in events
            if event["event_type"] == "character_reply"
        ]
        self.assertTrue(input_events)
        self.assertTrue(
            all("voice" not in event for event in input_events)
        )
        self.assertEqual(
            len(self.voice_service.calls),
            len(character_events),
        )
        self.assertTrue(
            all(event.get("voice", {}).get("job_id") for event in character_events)
        )
        self.assertIn(
            character_events[0]["event_id"],
            {
                context["event_id"]
                for context in self.voice_service.calls[1]["context_events"]
            },
        )

    async def test_parse_error_stops_cast_and_never_submits_tts(self):
        async def generate_parse_error(_context):
            return StructuredReply(
                action="无",
                dialogue="抱歉，刚才有点没听清，可以再说一次吗？",
                source_format="parse_error",
            )

        self.character_runtime.generate_reply = generate_parse_error
        created = await self._create_session()
        response = await self.client.post(
            "/director/turn",
            json={
                "session_id": created["session_id"],
                "user_uuid": created["user_uuid"],
                "generate_voice": True,
                "events": [
                    {
                        "content": "请说说今天的训练。",
                        "event_type": "dialogue",
                    }
                ],
            },
        )

        self.assertEqual(response.status_code, 200)
        character_events = [
            event
            for event in response.json()["events"]
            if event["event_type"] == "character_reply"
        ]
        self.assertEqual(len(character_events), 1)
        self.assertEqual(character_events[0]["source_format"], "parse_error")
        self.assertNotIn("voice", character_events[0])
        self.assertEqual(self.voice_service.calls, [])

    async def test_regenerate_reply_reuses_event_id_and_only_voices_new_revision(self):
        created = await self._create_session()
        turn_response = await self.client.post(
            "/director/turn",
            json={
                "session_id": created["session_id"],
                "user_uuid": created["user_uuid"],
                "generate_voice": True,
                "events": [
                    {
                        "content": "请说说今天的训练。",
                        "event_type": "dialogue",
                    }
                ],
            },
        )
        self.assertEqual(turn_response.status_code, 200)
        character_events = [
            event
            for event in turn_response.json()["events"]
            if event["event_type"] == "character_reply"
        ]
        original = character_events[-1]
        original_voice_calls = len(self.voice_service.calls)

        response = await self.client.post(
            (
                f"/director/sessions/{created['session_id']}"
                f"/events/{original['event_id']}/regenerate"
            ),
            json={
                "user_uuid": created["user_uuid"],
                "generate_voice": True,
            },
        )

        self.assertEqual(response.status_code, 200)
        replacement = response.json()["event"]
        self.assertEqual(replacement["event_id"], original["event_id"])
        self.assertEqual(replacement["sequence"], original["sequence"])
        self.assertEqual(replacement["revision"], 1)
        self.assertNotEqual(replacement["dialogue"], original["dialogue"])
        self.assertEqual(
            len(self.voice_service.calls),
            original_voice_calls + 1,
        )
        self.assertEqual(
            self.voice_service.calls[-1]["utterance_id"],
            f"{original['event_id']}:r1",
        )
        self.assertEqual(
            replacement["voice"]["job_id"],
            f"tts-{original['event_id']}:r1",
        )

    async def test_create_custom_scene_with_multiple_characters(self):
        response = await self.client.post(
            "/director/sessions",
            json={
                "custom_scene": {
                    "name": "河边散步",
                    "initial_state": {
                        "location": "河边",
                        "time": "黄昏",
                        "weather": "微风",
                    },
                    "opening_narration": "夕阳落在河面上。",
                },
                "story_outline": "聊到下一场比赛，但不强制进度。",
                "character_names": ["角色A", "角色B"],
                "user_uuid": USER_A,
            },
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["scene_state"]["location"], "河边")
        self.assertEqual(payload["story_outline"], "聊到下一场比赛，但不强制进度。")
        self.assertEqual(len(payload["participants"]), 3)
        self.assertTrue(payload["template"]["template_id"].startswith("custom_"))

    async def test_stream_emits_scene_events_then_done(self):
        created = await self._create_session()
        response = await self.client.post(
            "/director/turn_stream",
            json={
                "session_id": created["session_id"],
                "user_uuid": created["user_uuid"],
                "events": [
                    {
                        "content": "夜幕降临。",
                        "speaker": {
                            "actor_id": "narrator",
                            "actor_type": "narrator",
                            "display_name": "环境"
                        },
                        "event_type": "scene_event"
                    }
                ]
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("event: scene_event", response.text)
        self.assertEqual(response.text.count("event: character_reply"), 2)
        self.assertLess(
            response.text.index("event: character_reply"),
            response.text.index("event: done"),
        )

    async def test_history_list_resume_after_memory_loss_and_delete(self):
        created = await self._create_session()
        turn_response = await self.client.post(
            "/director/turn",
            json={
                "session_id": created["session_id"],
                "user_uuid": created["user_uuid"],
                "events": [{"content": "训练场的灯亮了。", "event_type": "scene_event"}],
            },
        )
        self.assertEqual(turn_response.status_code, 200)

        history_response = await self.client.get(
            "/director/history",
            params={"user_uuid": created["user_uuid"]},
        )
        self.assertEqual(history_response.status_code, 200)
        self.assertEqual(len(history_response.json()["scenes"]), 1)
        self.assertEqual(
            history_response.json()["scenes"][0]["session_id"],
            created["session_id"],
        )

        self.sessions.clear()
        resume_response = await self.client.post(
            f"/director/history/{created['session_id']}/resume",
            json={"user_uuid": created["user_uuid"]},
        )
        self.assertEqual(resume_response.status_code, 200)
        self.assertEqual(resume_response.json()["turn_index"], 1)
        self.assertIn((USER_A, created["session_id"]), self.sessions)

        wrong_user_delete = await self.client.delete(
            f"/director/history/{created['session_id']}",
            params={"user_uuid": "00000000-0000-4000-8000-000000000099"},
        )
        self.assertEqual(wrong_user_delete.status_code, 404)
        self.assertIn((USER_A, created["session_id"]), self.sessions)

        delete_response = await self.client.delete(
            f"/director/history/{created['session_id']}",
            params={"user_uuid": created["user_uuid"]},
        )
        self.assertEqual(delete_response.status_code, 200)
        self.assertNotIn((USER_A, created["session_id"]), self.sessions)
        history_response = await self.client.get(
            "/director/history",
            params={"user_uuid": created["user_uuid"]},
        )
        self.assertEqual(history_response.json()["scenes"], [])

    async def test_browser_snapshot_recovers_after_ephemeral_storage_loss(self):
        created = await self._create_session()
        turn_response = await self.client.post(
            "/director/turn",
            json={
                "session_id": created["session_id"],
                "user_uuid": created["user_uuid"],
                "events": [{"content": "夜色更深了。", "event_type": "scene_event"}],
            },
        )
        self.assertEqual(turn_response.status_code, 200)
        live_response = await self.client.get(
            f"/director/sessions/{created['session_id']}",
            params={"user_uuid": created["user_uuid"]},
        )
        snapshot = live_response.json()

        self.sessions.clear()
        for history_file in Path(self.temp_dir.name).rglob("scene.jsonl"):
            history_file.unlink()

        missing_history = await self.client.post(
            f"/director/history/{created['session_id']}/resume",
            json={"user_uuid": created["user_uuid"]},
        )
        self.assertEqual(missing_history.status_code, 404)

        hidden_snapshot = copy.deepcopy(snapshot)
        hidden_snapshot["events"][0]["hidden"] = True
        rejected = await self.client.post(
            "/director/sessions/recover",
            json={
                "user_uuid": created["user_uuid"],
                "snapshot": hidden_snapshot,
            },
        )
        self.assertEqual(rejected.status_code, 400)

        recovered = await self.client.post(
            "/director/sessions/recover",
            json={
                "user_uuid": created["user_uuid"],
                "snapshot": snapshot,
            },
        )
        self.assertEqual(recovered.status_code, 200)
        self.assertEqual(
            [event["event_id"] for event in recovered.json()["events"]],
            [event["event_id"] for event in snapshot["events"]],
        )
        self.assertEqual(recovered.json()["scene_state"], snapshot["scene_state"])
        self.assertEqual(recovered.json()["turn_index"], 1)

        continued = await self.client.post(
            "/director/turn",
            json={
                "session_id": created["session_id"],
                "user_uuid": created["user_uuid"],
                "events": [{"content": "我们回去吧。", "event_type": "dialogue"}],
            },
        )
        self.assertEqual(continued.status_code, 200)
        self.assertEqual(continued.json()["turn_index"], 2)

    async def test_live_scene_access_is_scoped_to_browser_user(self):
        created = await self._create_session()
        wrong_user = "00000000-0000-4000-8000-000000000099"

        get_response = await self.client.get(
            f"/director/sessions/{created['session_id']}",
            params={"user_uuid": wrong_user},
        )
        self.assertEqual(get_response.status_code, 404)

        turn_response = await self.client.post(
            "/director/turn",
            json={
                "session_id": created["session_id"],
                "user_uuid": wrong_user,
                "events": [{"content": "不应写入", "event_type": "dialogue"}],
            },
        )
        self.assertEqual(turn_response.status_code, 404)

        snapshot = created | {"user_uuid": wrong_user}
        recover_response = await self.client.post(
            "/director/sessions/recover",
            json={"user_uuid": wrong_user, "snapshot": snapshot},
        )
        self.assertEqual(recover_response.status_code, 404)

    async def test_recovered_ids_and_deletion_are_namespaced_by_credential(self):
        scene = await self._create_session()
        scene_id = scene["session_id"]
        self.assertEqual((await self.client.get(f"/director/sessions/{scene_id}", headers=AUTH_B)).status_code, 404)
        self.assertEqual((await self.client.post(f"/director/history/{scene_id}/resume", headers=AUTH_B,
                                                 json={"user_uuid": USER_A})).status_code, 404)
        self.assertEqual((await self.client.get("/director/history", headers=AUTH_B)).json()["scenes"], [])
        copy_for_b = {**scene, "user_uuid": USER_B, "story_outline": "B 的本地副本"}
        restored = await self.client.post("/director/sessions/recover", headers=AUTH_B,
                                         json={"user_uuid": USER_B, "snapshot": copy_for_b})
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.json()["story_outline"], copy_for_b["story_outline"])
        self.assertEqual((await self.client.delete(f"/director/history/{scene_id}", headers=AUTH_B)).status_code, 200)
        other = await self.client.get(f"/director/sessions/{scene_id}")
        self.assertEqual(other.json()["story_outline"], scene["story_outline"])


if __name__ == "__main__":
    unittest.main()

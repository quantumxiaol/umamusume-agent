"""Exercise upgrades entirely with synthetic legacy files and two isolated clients."""
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from tests import test_server_app as fixtures
from tests.server_support import AUTH_B, USER_A
from umamusume_agent.dialogue.memory import HistoryCheckpoint, prompt_digest, source_digest
from umamusume_agent.director import memory as scene_memory
from umamusume_agent.director.models import SceneEvent, SceneMemoryCheckpoint, SceneRecoverySnapshot
from umamusume_agent.legacy_history import RESTORED_DIALOGUES, restore_legacy_archive


OLD = '12345678-1234-4567-89ab-000000000001'


class LegacyHistoryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ServerApplicationTests.asyncSetUp
    make_app = fixtures.ServerApplicationTests.make_app
    load_session = fixtures.ServerApplicationTests.load_session

    async def test_dialogue_restore_coexists_with_new_turns_retains_memory_and_original_bytes(self):
        _, services, client = self.make_app()
        store = services.session_store
        root = Path(services.settings.DIALOGUE_HISTORY_DIRECTORY)
        with patch.object(store, 'history_dir', root):
            old = store.create(self.character, user_uuid=OLD)
            old.add_message('user', OLD)  # User text can contain the original UUID.
            raw = '{ "dialogue": "回来啦", "action": "点头" }'
            old.add_message('assistant', '回来啦', action='点头', dialogue='回来啦', model_content=raw)
            cp = HistoryCheckpoint(user_uuid=OLD, character_id=self.character.id, covered_messages=2,
                                   source_digest=source_digest(old.history), prompt_digest=prompt_digest(old), summary='旧约定')
            old._append_history_event({'event': 'context_checkpoint', 'checkpoint': cp.model_dump(mode='json'),
                                       'checkpoints': [cp.model_dump(mode='json')]})
        before = old.history_file.read_bytes()
        active = await self.load_session(client)
        current = store.sessions[active['session_id']]
        current.add_message('user', '新版已写的内容')
        current_before = current.history_file.read_bytes()
        restore = lambda: restore_legacy_archive(root, store.history_dir, 'history.jsonl', legacy_user=OLD, owner=USER_A)
        self.assertIn('1 份', restore())
        self.assertEqual(current.history_file.read_bytes(), current_before)
        self.assertIn('已恢复过', restore())
        messages = (await client.get('/history')).json()['messages']
        self.assertEqual([m['content'] for m in messages], [OLD, '回来啦', '新版已写的内容'])
        self.assertEqual(messages[1]['model_content'], raw)
        resumed = await self.load_session(client)
        self.assertEqual(resumed['context_checkpoint']['checkpoint_id'], cp.checkpoint_id)
        self.assertEqual(resumed['context_checkpoints'][0]['user_uuid'], USER_A)
        self.assertEqual((await client.get('/history', headers=AUTH_B)).json()['messages'], [])
        await client.post('/history/import', json={'session_id': resumed['session_id'],
                          'messages': [{'role': 'user', 'content': '新版替换存档'}]})
        self.assertEqual([m['content'] for m in (await client.get('/history')).json()['messages']], ['新版替换存档'])
        params = {'restored_only': 'true', 'character_name': self.character.name_en, 'limit': 0}
        original = (await client.get('/history', params=params)).json()
        self.assertEqual([m['content'] for m in original['messages']], [OLD, '回来啦'])
        self.assertEqual(original['context_checkpoint']['checkpoint_id'], cp.checkpoint_id)
        self.assertEqual((await client.get('/history', params=params, headers=AUTH_B)).json()['messages'], [])
        await client.delete('/history', params={'character_name': self.character.name_en})
        self.assertIn('已恢复过', restore())
        self.assertEqual((await client.get('/history')).json()['messages'], [])
        self.assertEqual((await client.get('/history', params=params)).json()['messages'], [])
        self.assertEqual(old.history_file.read_bytes(), before)

    async def test_director_restore_keeps_ids_revisions_checkpoints_and_writes_only_to_copy(self):
        _, services, client = self.make_app()
        service = services.director_service
        root = Path(services.settings.DIRECTOR_HISTORY_DIRECTORY)
        template = (await client.get('/director/templates')).json()['templates'][0]['template_id']
        with patch.object(service, 'history_dir', root):
            old = await service.create_session(user_uuid=OLD, template_id=template,
                                               character_names=[self.character.name_zh], story_outline='旧大纲')
        first = old.timeline.public_events()[0]
        last = old.append_event(SceneEvent(turn_index=1, event_type='dialogue', actor=old.player, content='继续'))
        cp = SceneMemoryCheckpoint(session_id=old.session_id, user_uuid=OLD, covered_events=1,
            covered_event_id=first.event_id, trigger_event_count=2, trigger_event_id=last.event_id,
            trigger_turn_index=1, source_digest=scene_memory.source_digest([first]),
            prompt_digest=scene_memory.prompt_digest(old, services.settings), summary='旧场景记忆')
        old.history.append({'event': 'scene_checkpoint', 'checkpoint': cp.model_dump(mode='json')})
        before = old.history_file.read_bytes()
        self.assertEqual((await client.get('/director/history')).json()['scenes'], [])
        restore = lambda: restore_legacy_archive(root, service.history_dir, 'scene.jsonl', legacy_user=OLD, owner=USER_A)
        self.assertIn('1 份', restore())
        resume = await client.post(f'/director/history/{old.session_id}/resume', json={'user_uuid': USER_A})
        self.assertEqual(resume.status_code, 200, resume.text)
        data = resume.json()
        self.assertEqual(data['story_outline'], '旧大纲')
        self.assertEqual(data['events'][-1]['event_id'], last.event_id)
        self.assertEqual(data['context_checkpoint']['checkpoint_id'], cp.checkpoint_id)
        self.assertEqual(data['context_checkpoint']['user_uuid'], USER_A)
        self.assertEqual((await client.get('/director/history', headers=AUTH_B)).json()['scenes'], [])
        services.director_sessions.clear()
        stale = {**data, 'story_outline': '过时的本地大纲'}
        recovery = await client.post('/director/sessions/recover', json={'snapshot': stale, 'user_uuid': USER_A})
        self.assertEqual(recovery.json()['story_outline'], '旧大纲')
        self.assertEqual(len(list((service.history_dir / USER_A).rglob('scene.jsonl'))), 1)
        # This native version could already exist when an operator imports the
        # archive. The recovered copy remains available independently by ID.
        native = {**data, 'story_outline': '新版剧情', 'context_checkpoint': None, 'context_checkpoints': []}
        await service.recover_browser_snapshot(user_uuid=USER_A, snapshot=SceneRecoverySnapshot.model_validate(native))
        services.director_sessions.clear()
        resume = await client.post(f'/director/history/{old.session_id}/resume', json={'user_uuid': USER_A})
        self.assertEqual(resume.json()['story_outline'], '新版剧情')
        path = f'/director/history/{old.session_id}/restored'
        self.assertEqual((await client.get(path)).json()['story_outline'], '旧大纲')
        self.assertEqual((await client.get(path, headers=AUTH_B)).status_code, 404)
        self.assertEqual(len((await client.get('/director/history')).json()['scenes']), 1)
        self.assertEqual((await client.delete(f'/director/history/{old.session_id}')).status_code, 200)
        self.assertIn('已恢复过', restore())
        self.assertEqual((await client.get('/director/history')).json()['scenes'], [])
        self.assertEqual(old.history_file.read_bytes(), before)

    async def test_invalid_source_publishes_no_partial_directory_and_retry_succeeds(self):
        src = self.root / 'backup'
        target = self.root / 'new'
        for name, user in [('a', OLD), ('b', USER_A)]:
            session = src / OLD / name
            session.mkdir(parents=True)
            (session / 'history.jsonl').write_text(json.dumps({'event': 'message', 'user_uuid': user}))
        restore = lambda: restore_legacy_archive(src, target, 'history.jsonl', legacy_user=OLD, owner=USER_A)
        with self.assertRaises(ValueError):
            restore()
        self.assertFalse((target / USER_A / RESTORED_DIALOGUES).exists())
        (src / OLD / 'b' / 'history.jsonl').write_text(json.dumps({'event': 'message', 'user_uuid': OLD}))
        with (src / OLD / 'b' / 'history.jsonl').open('a') as file:
            file.write('\n{"unfinished legacy line"\n')
        with ThreadPoolExecutor(max_workers=2) as pool:
            copies = [pool.submit(restore) for _ in range(2)]
            results = [copy.result() for copy in copies]
        self.assertEqual(sorted(results), sorted(['已恢复 2 份存档', '已恢复过，保留现有副本']))
        self.assertIn('unfinished legacy line', (target / USER_A / RESTORED_DIALOGUES / 'b' / 'history.jsonl').read_text())

    async def test_stale_automatic_recovery_cannot_replace_another_tab_or_undo_a_clear(self):
        _, services, client = self.make_app()
        first = await self.load_session(client)
        other = await self.load_session(client)
        session = services.session_store.sessions[other['session_id']]
        session.add_message('user', '另一页的新消息')
        request = {'session_id': first['session_id'], 'source': 'browser_recovery',
                   'messages': [{'role': 'user', 'content': '过时缓存'}]}
        for expected in [['另一页的新消息'], []]:
            result = await client.post('/history/import', json=request)
            self.assertEqual(result.status_code, 409)
            self.assertEqual([m['content'] for m in (await client.get('/history')).json()['messages']], expected)
            if expected:
                await client.delete('/history', params={'character_name': self.character.name_zh})

    async def test_browser_recovery_appends_only_a_verified_suffix_and_can_be_retried(self):
        _, services, client = self.make_app()
        first = await self.load_session(client)
        original = services.session_store.sessions[first['session_id']]
        raw = '{ "dialogue": "约好了", "action": "点头" }'
        original.add_message('user', '明天训练')
        original.add_message('assistant', '约好了', action='点头', dialogue='约好了', model_content=raw)
        original_file = original.history_file.read_bytes()
        next_session = await self.load_session(client)
        records = [{'role': 'user', 'content': '明天训练'}, {'role': 'assistant', 'content': '约好了',
                    'action': '点头', 'dialogue': '约好了'}, {'role': 'user', 'content': '出发吧'}]
        request = {'session_id': next_session['session_id'], 'source': 'browser_recovery', 'messages': records}
        for expected in (1, 0):
            response = await client.post('/history/import', json=request)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['imported_messages'], expected)
            self.assertFalse(response.json()['replace_current'])
        self.assertEqual(original.history_file.read_bytes(), original_file)
        self.assertEqual(services.session_store.sessions[next_session['session_id']].history[1]['content'], raw)
        self.assertEqual([m['content'] for m in (await client.get('/history')).json()['messages']],
                         ['明天训练', '约好了', '出发吧'])
        records[0]['content'] = '另一条故事'
        self.assertEqual((await client.post('/history/import', json=request)).status_code, 409)

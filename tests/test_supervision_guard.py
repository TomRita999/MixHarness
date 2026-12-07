import asyncio
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

from mixharness import clients, video_review, workspace
from mixharness.engine import MAX_SUPERVISION_TURNS, MAX_SUPERVISION_VIDEO_CALLS, open_engine
from mixharness.providers import Turn, tool_names
from mixharness.store import new_id
from tests.test_video_media import ROOT, recording


class SupervisionGuardTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / '.work' / 'tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=scratch))).resolve()
        self.engine = self.enterContext(open_engine(self.root, self.root / 'library'))
        self.store = self.engine.store

    def make_jobs(self, backend='api', payload=None):
        self.sid = new_id()
        st = self.store
        with st.db:
            st.create(self.sid, self.root, 'gemini', 'gpt', backend=backend)
            self.sup = st.enqueue(st.session(self.sid), 'supervision', payload)
            self.report = st.enqueue(st.session(self.sid), 'report')
            st.db.execute("UPDATE jobs SET status='running' WHERE id=?", (self.sup,))
            st.db.execute("UPDATE jobs SET status='waiting' WHERE id=?", (self.report,))
        self.backend = backend
        return self.job()

    def job(self, jid=None):
        return dict(self.store.job(jid or self.sup), backend=self.backend)

    def verdict(self):
        events = self.store.snapshot(self.sid)['events']
        return [e['meta']['verdict'] for e in events if e['meta'].get('job') == self.sup and 'verdict' in e['meta']]

    def save(self, name, args, cursor=None):
        with self.store.db:
            self.store.save_turn(self.job(), cursor or new_id(), 0, '',
                                 [dict(cid=new_id(), name=name, args=args)], backend=self.backend)
        return self.store.calls(self.job())[-1]

    def test_ordinary_guidance_is_delivered_without_skipping(self):
        self.make_jobs()
        texts = ['重点查爆炸特效', '先别写报告，继续查', '不要跳过监工', '报告加一段部署说明', '引用“别再查”']
        for text in texts:
            self.engine.submit(self.sid, text, new_id())
            self.assertNotEqual(self.job()['status'], 'done')
            self.assertEqual(self.job(self.report)['status'], 'waiting')
        _, _, context, _ = self.engine.supervision_input(self.job(), self.store.session(self.sid))
        parsed = json.loads(context)
        self.assertEqual(next(iter(parsed)), '用户对本任务的引导')
        self.assertEqual(parsed['用户对本任务的引导'], texts)
        self.assertEqual(parsed['共享记录'], [])
        self.assertEqual(self.verdict(), [])

    def test_explicit_direct_report_cancels_review_and_reports_skipped(self):
        async def exercise(stopped):
            self.make_jobs()
            task = None
            if stopped:
                await self.engine.stop_session(self.sid)
            else:
                task = asyncio.create_task(asyncio.Event().wait())
                self.engine.active[self.sup] = task
            self.engine.submit(self.sid, '直接撰写报告吧，你别在那一直查了', new_id())
            if task:
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.engine.active.pop(self.sup)
            self.assertEqual(self.job()['status'], 'done')
            self.assertEqual(self.verdict(), ['skipped'])
            self.assertEqual(self.job(self.report)['status'], 'ready')
            self.assertEqual(self.store.calls(self.job()), [])
            self.assertEqual(self.engine._supervision_turns_used(self.job()), 0)
            _, _, context, _ = self.engine.turn_input(self.job(self.report), self.store.session(self.sid), [])
            self.assertIn('跳过监工审查（未完成核查）', context)
        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                asyncio.run(exercise(stopped))

    def test_reads_and_video_calls_are_deduplicated_and_capped(self):
        self.make_jobs()
        (self.root / 'details.txt').write_text('测试素材', encoding='utf-8')
        (self.root / 'review.mp4').write_bytes(recording('.mp4'))
        def run(name, args):
            call = self.save(name, args)
            sources = self.engine.sources(self.store.session(self.sid))
            asyncio.run(self.engine.tool(self.job(), call, sources))
            return self.store.calls(self.job())[-1]['result']
        with patch.object(workspace, 'read_source', wraps=workspace.read_source) as read:
            self.assertIn('测试素材', run('read_file', {'path': 'details.txt'})['text'])
            self.assertTrue(run('read_file', {'path': 'details.txt', 'start_line': 1})['duplicate'])
            self.assertEqual(read.call_count, 1)
        with patch.object(video_review, 'extract_video_frames', wraps=video_review.extract_video_frames) as decode:
            first = dict(path='review.mp4', start_sec=0, end_sec=.1, count=1)
            self.assertTrue(run('inspect_video_frames', first)['frames'])
            self.assertTrue(run('inspect_video_frames', dict(first, start_sec=0.0))['duplicate'])
            for i in range(1, MAX_SUPERVISION_VIDEO_CALLS):
                self.assertTrue(run('inspect_video_frames', dict(first, start_sec=i/8, end_sec=(i+1)/8))['frames'])
            self.assertTrue(run('inspect_video_frames', dict(first, start_sec=.8, end_sec=.95))['limit_reached'])
            self.assertEqual(decode.call_count, MAX_SUPERVISION_VIDEO_CALLS)
        _, _, context, _ = self.engine.supervision_input(self.job(), self.store.session(self.sid))
        self.assertEqual(len(json.loads(context)['已核查清单']), 1 + MAX_SUPERVISION_VIDEO_CALLS)

    def test_terminal_turn_allows_only_verdict_and_never_loops(self):
        for judgment in ('pass', 'invalid', None):
            with self.subTest(judgment=judgment):
                job = self.make_jobs(payload={'supervision_requests': MAX_SUPERVISION_TURNS - 1})
                calls = [dict(cid='read', name='read_file', args={'path': 'must-not-read'})]
                if judgment:
                    calls.append(dict(cid='verdict', name='submit_supervision', args={'verdict': judgment, 'summary': '测试结论'}))
                async def reply(_key, req, context, _results, _preview):
                    self.assertEqual(tool_names('supervision', req['payload']), ['submit_supervision'])
                    self.assertEqual(req['payload']['supervision_requests'], MAX_SUPERVISION_TURNS)
                    return Turn(new_id(), '', calls)
                with patch('mixharness.engine.google_turn', AsyncMock(side_effect=reply)) as model:
                    asyncio.run(self.engine.execute(job, 'offline'))
                    model.assert_awaited_once()
                self.assertEqual(self.job()['status'], 'done')
                self.assertEqual(self.verdict(), ['pass' if judgment == 'pass' else 'escalate'])
                self.assertEqual(self.job(self.report)['status'], 'ready')
                self.assertFalse(self.store.calls(self.job()))

    def test_over_budget_legacy_jobs_settle_without_requests_or_reads(self):
        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                self.make_jobs(payload={} if legacy else {'supervision_requests': MAX_SUPERVISION_TURNS})
                if legacy:
                    for _ in range(MAX_SUPERVISION_TURNS+1):
                        self.save('read_file', {'path': 'must-not-read'})
                with patch('mixharness.engine.google_turn', AsyncMock()) as model, patch.object(workspace, 'read_source') as read:
                    asyncio.run(self.engine.execute(self.job(), 'offline'))
                    model.assert_not_called()
                    read.assert_not_called()
                self.assertEqual(self.verdict(), ['escalate'])
                self.assertEqual(self.job(self.report)['status'], 'ready')

    def test_antigravity_reuses_only_own_session_and_bounds_retry(self):
        video = self.root / 'review.mp4'
        video.write_bytes(recording('.mp4'))
        self.make_jobs('clients', {'video_reviews': [{'path': str(video), 'stamp': video_review.file_stamp(video), 'name': video.name}]})
        with self.store.db:
            self.store.db.execute("UPDATE sessions SET antigravity_session='shared-ag' WHERE id=?", (self.sid,))
        traces, responses, opens = [], [], []
        verdict = json.dumps({'text': '', 'calls': [{'name': 'submit_supervision',
                             'arguments': json.dumps({'verdict': 'pass', 'summary': '证据充分'})}]})

        class Rpc:
            async def initialize(self, kind):
                return {'agentCapabilities': {'promptCapabilities': {'image': True}}}

            async def request(self, method, params, notify=None):
                traces.append((method, params))
                if method in ('session/new', 'session/load'):
                    sid = params.get('sessionId') or new_id()
                    return {'sessionId': sid, 'modes': {'currentModeId': 'default'},
                            'models': {'currentModelId': 'gemini', 'availableModels': [{'modelId': 'gemini'}]}}
                if method == 'session/prompt':
                    out = responses.pop(0)
                    notify('session/update', {'sessionId': params['sessionId'], 'update': {
                        'sessionUpdate': 'agent_message_chunk', 'content': {'text': out}}})
                    return {'stopReason': 'end_turn'}
                raise AssertionError(method)

        @asynccontextmanager
        async def connection(client, **kwargs):
            opens.append(kwargs['private'])
            yield Rpc()

        async def send(*raw):
            responses.extend(raw)
            job = self.job()
            req, _, context, _ = self.engine.supervision_input(job, self.store.session(self.sid), self.store.calls(job))
            self.assertTrue(self.engine.reserve_supervision_request(req))
            await clients.workflow_turn(self.engine, req, context, self.root)

        with patch.object(clients, 'connection', connection):
            asyncio.run(send(verdict))
            binding = self.job()['payload']['ag_session']
            self.assertEqual(self.job()['payload']['ag_model'], 'gemini')
            self.assertEqual(self.store.session(self.sid)['antigravity_session'], 'shared-ag')
            self.assertEqual(traces[0][0], 'session/new')
            self.assertTrue(any(p['type'] == 'image' for p in traces[1][1]['prompt']))
            traces.clear()
            asyncio.run(send('⚠ code 404 NOT_FOUND: session invalid', verdict))
            self.assertEqual([m for m, _ in traces], ['session/load', 'session/prompt', 'session/new', 'session/prompt'])
            self.assertEqual(traces[0][1]['sessionId'], binding)
            self.assertFalse(any(p['type'] == 'image' for p in traces[1][1]['prompt']))
            self.assertTrue(any(p['type'] == 'image' for p in traces[3][1]['prompt']))
            self.assertNotEqual(self.job()['payload']['ag_session'], binding)
            self.assertEqual(self.job()['payload']['supervision_requests'], 3)
            traces.clear()
            self.assertTrue(self.engine.reserve_supervision_request(self.job()))
            self.assertTrue(self.engine.reserve_supervision_request(self.job()))
            with self.assertRaises(clients.ClientError):
                asyncio.run(send('⚠ code 404 NOT_FOUND: session invalid'))
            self.assertEqual([m for m, _ in traces], ['session/load', 'session/prompt'])
            self.assertEqual(self.job()['payload']['supervision_requests'], 6)
            self.assertTrue(all(p.endswith('supervise') for p in opens))

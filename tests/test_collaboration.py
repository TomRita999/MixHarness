import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from mixharness.desktop_widgets import Timeline
from mixharness.engine import open_engine
from mixharness.providers import FUNCTIONS, PROMPTS, Plan, Turn, instructions
from mixharness.store import new_id
from tests.qt_app import application


class CollaborationTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / '.work' / 'tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=scratch))).resolve()
        self.engine = self.enterContext(open_engine(self.root, self.root / 'library'))
        self.store = self.engine.store

    def session(self):
        sid = new_id()
        with self.store.db:
            self.store.create(sid, self.root, 'gemini', 'gpt')
        return sid

    def plan(self, sid, **changes):
        self.engine.submit(sid, '按要求完成改动', new_id(), intent='revise')
        plan_job = self.store.one("SELECT * FROM jobs WHERE sid=? AND kind='plan' AND status='ready'", sid)
        self.engine.set_status(plan_job, 'running')
        payload = dict(engineering=None, verification=None, report=None, reply='')
        payload.update(changes)
        plan = Plan.model_validate(payload)
        self.store.apply_plan(plan_job, plan.model_dump(), plan.reply)

    def task(self, sid, kind):
        return dict(self.store.one('SELECT * FROM jobs WHERE sid=? AND kind=? ORDER BY rowid DESC LIMIT 1', sid, kind), backend='api')

    def finish_engineering(self, sid):
        job = self.task(sid, 'engineering')
        self.engine.set_status(job, 'running')
        reply = Turn(new_id(), '定向检查已完成。')
        with patch('mixharness.engine.openai_turn', AsyncMock(return_value=reply)) as send:
            asyncio.run(self.engine.execute(job, 'offline'))
            send.assert_awaited_once()
        self.assertEqual(self.store.job(job['id'])['status'], 'done')

    def test_shared_checklist_survives_review_and_rework(self):
        sid = self.session()
        criteria = ['保留现有播放功能', '异常路径有明确提示', '定向回归测试通过']
        self.plan(sid, engineering='修复播放异常', engineering_mode='develop', supervise=True, acceptance_criteria=criteria)
        job = self.task(sid, 'engineering')
        self.assertEqual(job['payload']['acceptance_criteria'], criteria)
        self.assertTrue(all(f'- {item}' in instructions(job) for item in criteria))
        req = [e for e in self.store.snapshot(sid)['events'] if e['kind'] == 'requirements'][-1]
        self.assertIn(('验收清单', '；'.join(criteria)), req['trace'])
        self.finish_engineering(sid)
        review = self.task(sid, 'supervision')
        self.assertEqual(review['payload']['acceptance_criteria'], criteria)
        _, _, text, _ = self.engine.supervision_input(review, self.store.session(sid))
        self.assertEqual(json.loads(text)['验收清单'], criteria)
        with self.store.db:
            self.store.db.execute("UPDATE jobs SET status='running' WHERE id=?", (review['id'],))
            self.store.apply_supervision(review, 'reject', '缺少异常提示', ['补足提示'])
        rework = self.task(sid, 'engineering')
        self.assertNotEqual(rework['id'], job['id'])
        self.assertEqual(rework['payload']['acceptance_criteria'], criteria)
        self.assertTrue(all(f'- {item}' in instructions(rework) for item in criteria))

    def test_routine_dev_delivers_without_extra_report(self):
        for old in (False, True):
            with self.subTest(existing_report=old):
                sid = self.session()
                if old:
                    self.plan(sid, report='写一份原先约定的独立报告')
                    report = self.task(sid, 'report')
                self.plan(sid, engineering='修一个本地 Bug', engineering_mode='develop', report='' if old else None)
                reports = self.store.rows("SELECT * FROM jobs WHERE sid=? AND kind='report'", sid)
                if old:
                    self.assertEqual([(r['id'], r['status']) for r in reports], [(report['id'], 'obsolete')])
                else:
                    self.assertEqual(reports, [])
                self.finish_engineering(sid)
                final = next(e for e in self.store.snapshot(sid)['events'] if e['meta'].get('kind') == 'engineering'
                             and e['kind'] == 'message')
                self.assertEqual(final['body'], '定向检查已完成。')
                self.assertFalse(final.get('intermediate'))

    def test_autonomy_instructions_preserve_real_boundaries(self):
        for kind in ('engineering', 'verification'):
            with self.subTest(kind=kind):
                text = PROMPTS[kind]
                self.assertNotIn('【严格等待规则】', text)
                self.assertIn('可逆修改自行推进', text)
                self.assertIn('不得代做登录验证或规避沙箱和审批', text)
                self.assertIn('合并为一个具体问题', text)
        self.assertIn('不额外安排 Gemini report', PROMPTS['plan'])
        self.assertIn('已约定且仍需要的报告保持不变', PROMPTS['plan'])
        self.assertIn('常规选型', FUNCTIONS['ask_clarification'][1])
        self.assertIn('高风险动作需要授权', FUNCTIONS['ask_clarification'][1])

    def test_desktop_folds_finished_commentary_independently(self):
        app = application()
        sid = self.session()
        self.plan(sid, engineering='修测试', engineering_mode='develop', report='汇总结果')
        job = self.task(sid, 'engineering')
        self.engine.set_status(job, 'running')
        for text in ('先定位失败用例。', '修改完成，正在定向验证。'):
            self.engine.record_codex_progress(job, text, commentary=True, visible=True)
        running = self.store.snapshot(sid)['events']
        notes = [e['seq'] for e in running if e['meta'].get('commentary')]
        self.assertEqual(len(notes), 2)
        self.assertFalse(any(e.get('intermediate') for e in running if e['seq'] in notes))
        timeline = Timeline()
        timeline.resize(640, 480)
        timeline.show()
        try:
            timeline.update_events(running, {})
            app.processEvents()
            first, second = [timeline.event_rows[seq] for seq in notes]
            self.assertFalse(first.body.isHidden())
            self.assertFalse(second.body.isHidden())
            self.assertTrue(first.result_toggle.isHidden())
            with self.store.db:
                self.store.finish(job, '交付结果', {})
            finished = self.store.snapshot(sid)['events']
            self.assertTrue(all(e.get('intermediate') for e in finished if e['seq'] in notes))
            timeline.update_events(finished, {})
            app.processEvents()
            self.assertEqual([first.job, second.job], [f'note-{seq}' for seq in notes])
            self.assertTrue(first.body.isHidden() and second.body.isHidden())
            self.assertFalse(first.result_toggle.isHidden())
            self.assertIn('先定位失败用例', first.result_toggle.text())
            first.result_toggle.click()
            self.assertFalse(first.body.isHidden())
            self.assertTrue(second.body.isHidden())
        finally:
            timeline.close()
            app.processEvents()

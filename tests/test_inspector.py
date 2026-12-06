import tempfile
import unittest
from pathlib import Path

from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest

from mixharness import inspector_view as view, workspace
from mixharness.desktop import USER_ROLE, Window
from mixharness.engine import open_engine
from mixharness.providers import MODELS
from mixharness.store import new_id
from tests.qt_app import application


AT = '2026-12-06T08:15:00+00:00'


def task(ident, kind, status='done', **basis):
    return dict(id=ident, title=ident, kind=kind, status=status, basis=basis, at=AT, model='model', effort='medium')


def prompt(seq, body, direct=False):
    return dict(seq=seq, kind='message', actor='user', body=body, at=AT, meta=dict(direct=direct))


def assignment(starter, seq, *jobs, **versions):
    return dict(kind='requirements', actor='gemini', meta=dict(job=starter, source_messages=[seq],
                assigned=[dict(job=j) for j in jobs], versions=versions))


def artifact(ident, job, name, **meta):
    return dict(id=ident, job=job, name=name, meta=meta, at=AT)


def visible_ids(rows):
    return [row['id'] for row in rows if row['id']]


class InspectorViewTests(unittest.TestCase):
    def test_current_filters_history_and_obsolete_all_preserves_it(self):
        state = dict(tasks=[], events=[])
        for n in range(1, 4):
            p, e, v, r = (f'{prefix}{n}' for prefix in 'pevr')
            state['tasks'].extend([task(p, 'plan'), task(e, 'engineering', engineering=n),
                                   task(v, 'supervision', engineering=n), task(r, 'report', engineering=n)])
            state['events'].extend([prompt(n, f'用户需求 {n}'), assignment(p, n, e, r, engineering=n)])
        state['tasks'].extend([task('redo', 'engineering', engineering=3), task('obsolete', 'plan', 'obsolete')])
        rounds = view.group_rounds(state)
        self.assertEqual([t['id'] for t in rounds[2]['tasks']], ['p3', 'e3', 'v3', 'r3', 'redo'])
        current, badge = view.build_task_rows(state)
        self.assertEqual((visible_ids(current), badge), (['redo', 'r3', 'v3', 'e3', 'p3'], '第 3 轮'))
        shown, badge = view.build_task_rows(state, scope='all')
        self.assertEqual(badge, '共 4 轮')
        self.assertEqual(visible_ids(shown), visible_ids(current))
        header = next(r for r in shown if r['toggle'] == ('round', 'p1'))
        self.assertTrue(header['text'].startswith('▸ 第 1 轮'))
        self.assertIn(view.format_clock(AT)+' · 用户需求 1', header['text'])
        shown, _ = view.build_task_rows(state, scope='all', expanded_rounds={('tasks', 'obsolete'): True})
        self.assertTrue(any('已跳过' in r['text'] for r in shown if r['id'] == 'obsolete'))

    def test_interleaved_chat_explicit_assignments_and_late_results(self):
        state = dict(tasks=[task('p1', 'plan'), task('chat', 'gemini_chat'),
                            task('e1', 'engineering', 'running', engineering=1),
                            task('review', 'supervision', 'running', engineering=1),
                            task('check', 'verification', engineering=2)],
                     events=[prompt(1, '检查录屏'), prompt(2, '顺便问一句', True),
                             assignment('p1', 1, 'e1', engineering=1),
                             dict(kind='verification', actor='gemini', meta=dict(job='check', parent='e1'))],
                     artifacts=[artifact('late', 'review', '监工说明.md')])
        workflow, direct = view.group_rounds(state)
        self.assertEqual([t['id'] for t in workflow['tasks']], ['p1', 'e1', 'review', 'check'])
        self.assertEqual([a['id'] for a in workflow['core_artifacts']], ['late'])
        self.assertEqual([t['id'] for t in direct['tasks']], ['chat'])
        self.assertEqual([r['key'] for r in view.select_current_rounds([workflow, direct])], ['chat', 'p1'])
        rows, _ = view.build_artifact_rows(state)
        self.assertIn('第 1 轮', rows[0]['text'])

    def test_unknown_artifact_goes_to_other_group(self):
        state = dict(tasks=[task('p', 'plan')], artifacts=[artifact('orphan', 'missing', '旧成果.md'),
                                                          artifact('known', 'p', '交付.md')])
        self.assertEqual(visible_ids(view.build_artifact_rows(state)[0]), ['known'])
        rows, _ = view.build_artifact_rows(state, scope='all', expanded_rounds={('artifacts', '__unmapped__'): True})
        self.assertTrue(any('其他成果' in r['text'] for r in rows if r['row_type'] == 'round_header'))
        self.assertNotIn('第 1 轮', next(r for r in rows if r['id'] == 'orphan')['text'])

    def test_core_artifacts_and_collapsed_logs(self):
        state = dict(tasks=[task('p', 'plan'), task('e', 'engineering')], artifacts=[
            artifact('core', 'e', '撰写报告.md'), artifact('shell', 'e', 'command.log', command='dotnet build', exit_code=0),
            artifact('check', 'e', 'python-tests.log', kind='run_check', argv=['python', '-m', 'unittest'], exit_code=1),
            artifact('read', 'e', 'requirements.txt', kind='read_file')])
        for scope in ('current', 'all'):
            rows, _ = view.build_artifact_rows(state, scope=scope)
            self.assertEqual(visible_ids(rows), ['core'])
            self.assertTrue(any(r['text'] == '▸ 命令与检查日志（3 项）' for r in rows))
            rows, _ = view.build_artifact_rows(state, scope=scope, expanded_logs={'p'})
            self.assertEqual(visible_ids(rows), ['core', 'read', 'check', 'shell'])
            self.assertTrue(any('dotnet build · 退出码 0' in r['text'] for r in rows))
            self.assertTrue(any('python -m unittest · 退出码 1' in r['text'] for r in rows))
            self.assertTrue(any(view.format_clock(AT)+' · 第 1 轮' in r['text'] for r in rows))
        state['artifacts'].pop(0)
        rows, _ = view.build_artifact_rows(state)
        self.assertEqual([r['row_type'] for r in rows], ['log_toggle'])


class InspectorDesktopTests(unittest.TestCase):
    def test_scope_round_and_log_controls(self):
        app = application()
        scratch = Path(__file__).resolve().parents[1] / '.work' / 'tests'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch, prefix='inspector-') as temp:
            root = Path(temp)
            with open_engine(root, root/'library') as engine:
                st = engine.store
                models = {name: choices[0] for name, choices in MODELS.items()}
                sid = engine.create_session(**models, standalone=True)['id']
                other = engine.create_session(**models, standalone=True)['id']
                for n in (1, 2):
                    engine.submit(sid, f'第 {n} 次请求', new_id())
                    plan, = st.rows("SELECT * FROM jobs WHERE sid=? AND kind='plan' AND status='ready'", sid)
                    with st.db:
                        st.db.execute("UPDATE jobs SET status='running' WHERE id=?", (plan['id'],))
                    st.apply_plan(plan, {'engineering': f'实现第 {n} 项'}, '')
                    job, = st.rows("SELECT * FROM jobs WHERE sid=? AND kind='engineering' AND status='ready'", sid)
                    with st.db:
                        workspace.artifact(st, job, f'第 {n} 份报告.md', '内容', {'kind': 'engineering'})
                        workspace.artifact(st, job, 'command.log', '检查输出',
                                           {'kind': 'run_command', 'command': 'python -m unittest', 'exit_code': 0})
                        st.finish(job, '完成', {})

                window = Window(engine, QSettings(str(root/'ui.ini'), QSettings.Format.IniFormat))
                try:
                    window.show()
                    window.select_session(sid)
                    window.inspector.show()
                    window.tabs.setCurrentWidget(window.assets)
                    app.processEvents()
                    self.assertTrue(window.scope_current.isChecked())
                    self.assertEqual(window.tasks.count(), 2)
                    self.assertEqual(window.assets.count(), 2)
                    self.assertIn('第 2 份报告', window.assets.item(0).text())
                    self.assertIn('▸ 命令与检查日志', window.assets.item(1).text())

                    def click_row(widget, index):
                        item = widget.item(index)
                        widget.scrollToItem(item)
                        app.processEvents()
                        QTest.mouseClick(widget.viewport(), Qt.MouseButton.LeftButton, pos=widget.visualItemRect(item).center())
                        app.processEvents()

                    click_row(window.assets, 1)
                    self.assertEqual(window.assets.count(), 3)
                    self.assertIn('python -m unittest · 退出码 0', window.assets.item(2).text())
                    self.assertFalse(window.detail_button.isEnabled())
                    self.assertIsNone(window.assets.item(1).data(USER_ROLE))
                    click_row(window.assets, 1)
                    self.assertEqual(window.assets.count(), 2)

                    QTest.mouseClick(window.scope_all, Qt.MouseButton.LeftButton)
                    self.assertTrue(window.scope_all.isChecked())
                    self.assertIn('共 2 轮', window.inspector_badge.text())
                    self.assertEqual(window.assets.count(), 4)
                    self.assertTrue(window.assets.item(3).text().startswith('▸ 第 1 轮'))
                    click_row(window.assets, 3)
                    self.assertIn('第 1 份报告', window.assets.item(4).text())
                    self.assertFalse(window.detail_button.isEnabled())
                    QTest.keyClick(window.assets, Qt.Key.Key_Return)
                    self.assertEqual(window.assets.count(), 4)
                    click_row(window.assets, 2)
                    self.assertTrue(window.inspector_expanded_logs)
                    window.tabs.setCurrentWidget(window.brief)
                    self.assertTrue(window.inspector_bar.isHidden())
                    window.select_session(other)
                    self.assertFalse(window.inspector_expanded_logs)
                    self.assertFalse(window.inspector_expanded_rounds)
                    self.assertEqual(st.db.execute('SELECT count(*) FROM artifacts WHERE sid=?', (sid,)).fetchone()[0], 4)
                finally:
                    window.close()
                    app.processEvents()

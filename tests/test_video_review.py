import asyncio
import json
import shutil
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

from PIL import Image
from mixharness.engine import open_engine
from mixharness import clients, video_review as vr
from mixharness.attachments import Attachment
from mixharness.catalog import MODELS
from mixharness.desktop_widgets import Timeline, MediaPreviewStrip
from mixharness.providers import Turn
from mixharness.store import new_id
from PySide6.QtWidgets import QApplication, QDialog, QToolButton
from tests.test_video_media import ICON, ROOT, recording


class VideoReviewTests(unittest.TestCase):
    def setUp(self):
        scratch = ROOT / '.work' / 'tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=scratch))).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        self.clip = self.project / '动作.mp4'
        self.clip.write_bytes(recording('.mp4'))
        self.engine = self.enterContext(open_engine(self.root, self.root / 'library'))
        self.st = self.engine.store
        self.sid = self.session()

    def session(self):
        return self.engine.create_session(**{k: v[0] for k, v in MODELS.items()}, directory=self.project)['id']

    def job(self, kind, sid=None, **payload):
        sid = sid or self.sid
        with self.st.db:
            jid = self.st.enqueue(self.st.session(sid), kind, payload)
            self.st.db.execute("UPDATE jobs SET status='running' WHERE id=?", (jid,))
        return dict(self.st.job(jid), backend='api')

    def attach(self):
        item = Attachment.video('用户录屏.mp4', self.clip.read_bytes())
        draft = 'drafts/'+self.sid
        self.st.inputs.stage(draft, [item])
        self.engine.submit(self.sid, '检查画面', new_id(), draft=draft, recipient='gemini')
        return item

    def test_contact_sheet_cache_stamp_and_detail_frames_without_temp_files(self):
        before = set(self.root.rglob('*'))
        sheet = vr.probe_and_contact_sheet(self.clip)
        with Image.open(BytesIO(sheet['contact_sheet']['data'])) as im:
            self.assertEqual((im.format, im.width), ('JPEG', 1600))
        self.assertEqual(sheet['stamp'], vr.file_stamp(self.clip))
        self.assertIs(vr.probe_and_contact_sheet(self.clip), sheet)
        self.assertGreater(sheet['duration_sec'], 0)
        self.assertEqual(sheet['sampled_timestamps'], [i/8 for i in range(8)])
        for count, want in [(0, 1), (8, 6)]:
            frames = vr.extract_video_frames(self.clip, 0, 1, count=count)['frames']
            self.assertEqual(len(frames), want)
            for f in frames:
                self.assertTrue(f['data'].startswith(b'\xff\xd8') and f['thumb_b64'])
                self.assertIn(f['timestamp_sec'], sheet['sampled_timestamps'])
        self.assertEqual(before, set(self.root.rglob('*')))

    def test_image_inputs_caches_video_contact_sheet(self):
        item = self.attach()
        groups = list(self.st.inputs.for_session(self.sid).values())
        image, = self.engine.image_inputs(groups)
        sheet = vr.cached_contact_sheet('att:'+item.id)
        self.assertEqual((image['preview_kind'], image['data']), ('video_overview', sheet['contact_sheet']['data']))
        with patch.object(self.st.inputs, 'data', side_effect=AssertionError('重复读取原视频')):
            self.assertEqual(self.engine.image_inputs(groups), [image])

    def test_inspect_video_frames_local_attachment_scope_and_history_strip(self):
        item = self.attach()
        job = self.job('supervision')
        def inspect(job, path):
            args = dict(path=str(path), start_sec=0, end_sec=.75, count=3)
            with self.st.db:
                self.st.save_turn(job, new_id(), 0, '', [dict(cid='detail', name='inspect_video_frames', args=args)], backend='api')
            job.update(self.st.job(job['id']))
            call, = self.st.calls(job)
            asyncio.run(self.engine.tool(job, call, self.engine.sources(self.st.session(job['sid']))))
            return self.st.calls(job)
        calls = inspect(job, self.clip)
        req, _, text, _ = self.engine.turn_input(job, self.st.session(self.sid), calls)
        self.assertEqual(len(req['images']), 3)
        self.assertTrue(all(f['data'].startswith(b'\xff\xd8') for f in req['images']))
        event = self.st.snapshot(self.sid)['events'][-1]
        tile = event['meta']['media_previews'][0]
        self.assertEqual((tile['path'], tile['stamp'], tile['sid'], tile['kind']),
                         (str(self.clip), vr.file_stamp(self.clip), self.sid, 'video_frame'))
        history = self.engine.turn_input(self.job('engineering'), self.st.session(self.sid), [])[2]
        self.assertNotIn(tile['thumb_b64'], text+history+json.dumps(calls))
        self.assertNotIn('media_previews', history)
        self.assertEqual(inspect(job, item.id)[0]['result']['name'], item.name)
        with self.assertRaises(ValueError):
            inspect(self.job('supervision', self.session()), item.id)
        outside = self.root / 'private.mp4'
        outside.write_bytes(self.clip.read_bytes())
        with self.assertRaises(ValueError):
            inspect(job, outside)

    def test_engineering_video_delivery_triggers_single_supervision_with_sheet(self):
        for flag in (False, True):
            sid = self.session()
            job = self.job('engineering', sid, supervise=flag)
            reply = Turn(new_id(), f'交付：[动作演示]({self.clip.name})')
            with patch('mixharness.engine.openai_turn', AsyncMock(return_value=reply)):
                asyncio.run(self.engine.execute(job, 'offline'))
            self.assertEqual(self.st.job(job['id'])['error'], '')
            sup, = self.st.rows("SELECT * FROM jobs WHERE sid=? AND kind='supervision'", sid)
            self.assertEqual(sup['payload']['video_reviews'][0]['path'], str(self.clip))
            req, _, text, _ = self.engine.supervision_input(dict(sup, backend='api'), self.st.session(sid))
            self.assertIn('本轮交付视频视觉概览', json.loads(text))
            img, = req['images']
            self.assertTrue(img['data'].startswith(b'\xff\xd8'))
            tiles = [p for e in self.st.snapshot(sid)['events'] for p in e['meta'].get('media_previews', ())]
            self.assertEqual([t['kind'] for t in tiles], ['video_overview'])

    def test_project_reads_and_codex_imageview_previews_respect_boundary(self):
        pic = self.project / ICON.name
        shutil.copy(ICON, pic)
        job = self.job('engineering')
        clients.project_reads(self.engine, job, self.project, [str(pic), str(ICON)], 'Codex', viewed=True)
        clients.project_reads(self.engine, job, self.project, [self.clip.name], 'Antigravity')
        a, b = [e for e in self.st.snapshot(self.sid)['events'] if e['meta'].get('files_read')]
        self.assertIn('已查看图片', a['body'])
        self.assertIn('已读取', b['body'])
        self.assertEqual([p['path'] for p in a['meta']['media_previews']], [str(pic)])
        self.assertEqual(b['meta']['media_previews'][0]['kind'], 'video')

    def test_timeline_renders_visible_collapsed_thumbnails_dedup_and_reset(self):
        app = QApplication.instance() or QApplication([])
        job = self.job('engineering')
        self.engine.record_reads(job, 'Codex', [self.clip.name])
        event = self.st.snapshot(self.sid)['events'][-1]
        timeline = Timeline(self.st.inputs)
        timeline.show()
        try:
            timeline.update_events([event, dict(event, seq=event['seq']+1)], {})
            app.processEvents()
            self.assertIsInstance(timeline.group_media, MediaPreviewStrip)
            self.assertTrue(timeline.group_body.isHidden() and timeline.group_media.isVisible())
            tile, = timeline.group_media.findChildren(QToolButton)
            self.clip.unlink()
            tile.click()
            app.processEvents()
            dlg, = [w for w in app.topLevelWidgets() if isinstance(w, QDialog) and w.isVisible()]
            dlg.close()
            timeline.update_events([dict(event, kind='artifact', seq=event['seq']+2)], {})
            self.assertIsNone(timeline.group_media)
        finally:
            timeline.close()
            app.processEvents()

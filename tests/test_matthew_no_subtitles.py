import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.request import Request

from scripts import recover_matthew_no_subtitles as recovery
from scripts.pipeline_state import PipelineError, approve, approved_content, touch
from video_service import VideoError


def mp4(label):
    def box(kind, data):
        return struct.pack('>I', 8 + len(data)) + kind + data
    return box(b'ftyp', b'isom\x00\x00\x00\x00isomiso2') + box(b'moov', b'') + box(b'mdat', label)


OLD_BYTES = mp4(b'previous edit with text')
ORIGINAL = mp4(b'original provider image sequence')
CLEAN = mp4(b'new edit without text')


class MatthewSubtitleRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.site = self.root / 'site'
        (self.site / 'data').mkdir(parents=True)
        (self.site / 'generated').mkdir()
        self.old_sha = hashlib.sha256(OLD_BYTES).hexdigest()
        self.addCleanup(patch.stopall)
        patch.object(recovery, 'OLD_SHA', self.old_sha).start()
        self.old_path = 'generated/video-' + self.old_sha[:24] + '.mp4'
        (self.site / self.old_path).write_bytes(OLD_BYTES)
        self.stamp = '2026-12-02T03:21:22.927797Z'
        self.old = {'id': recovery.OLD_ID, 'sha256': self.old_sha, 'video_path': self.old_path,
            'poster_path': self.old_path[:-4] + '.jpg', 'character': 'Matthew', 'title': 'Matthew',
            'generation_method': 'character_remake', 'model': recovery.MODEL, 'kind': 'character',
            'created_at': self.stamp, 'generated_at': self.stamp, 'timestamp_basis': 'generation_completed',
            'source_photo_ids': [recovery.PHOTO_ID], 'source_photo_sha256': [recovery.PHOTO_SHA],
            'caption': 'Matthew has the hand moves.', 'hashtags': ['#Matthew', '#VirtualIdol', '#HandDance'],
            'shots': [{'framing': 'wide', 'overlay': 'Old burned-in text', 'action': 'hand gesture'}],
            'workflow_url': 'https://github.com/yjr927/idore_tools/actions/runs/46801058620'}
        self.unrelated_film = {'id': 'other-film', 'sha256': 'a'*64, 'character': 'Other character'}
        self.catalog_path = self.site / 'data/creations.json'
        self.catalog_path.write_text(json.dumps({'schema_version': 1, 'items': [self.old, self.unrelated_film]}))
        self.row = dict(copy.deepcopy(self.old), id=recovery.ROW_ID, remote_id=recovery.REMOTE_ID,
                        character_id=recovery.PHOTO_ID, status='pending_review', stage='review',
                        material_group='male', cast_type='solo', submission_reserved=True,
                        approval={'status': 'pending'}, agent_plan={'shots': copy.deepcopy(self.old['shots'])})
        self.row['hashtags'] = [{'tag': tag} for tag in self.old['hashtags']]
        touch(self.row)
        self.other_row = {'id': 'work-latest-observation', 'status': 'waiting_material'}
        self.document = {'schema_version': 1, 'items': [self.row, self.other_row], 'requests': ['existing-request']}
        self.saved = []
        self.downloads = 0

    def download(self, directory):
        self.downloads += 1
        directory.mkdir(parents=True)
        path = directory / 'original.mp4'
        path.write_bytes(ORIGINAL)
        return path

    def edit(self, source, destination):
        self.assertEqual(source.read_bytes(), ORIGINAL)
        destination.write_bytes(CLEAN)

    def archive(self, site, videos, run, repository):
        raw, model = videos[0]
        sha = hashlib.sha256(raw).hexdigest()
        path = 'generated/video-' + sha[:24] + '.mp4'
        (site / path).write_bytes(raw)
        catalog = json.loads(self.catalog_path.read_text())
        catalog['items'].insert(0, {'id': 'video-' + sha[:24], 'sha256': sha, 'video_path': path,
            'poster_path': path[:-4]+'.jpg', 'model': model, 'duration': 6, 'resolution': '720p',
            'aspect_ratio': '9:16', 'created_at': run['updated_at'],
            'workflow_url': 'https://github.com/' + repository + '/actions/runs/' + run['id']})
        self.catalog_path.write_text(json.dumps(catalog))

    def run_recovery(self, **kwargs):
        options = {'downloader': self.download, 'editor': self.edit, 'archiver': self.archive}
        options.update(kwargs)
        return recovery.recover(self.document, copy.deepcopy(recovery.EXPECTED_REQUEST), self.site, '999',
                                lambda doc: self.saved.append(copy.deepcopy(doc)), **options)

    def test_completed_task_uses_only_status_and_content_gets(self):
        requests = []
        def transport(request, **options):
            requests.append((request.get_method(), request.full_url))
            if request.full_url.endswith('/content'):
                return 200, {'Content-Type': 'video/mp4'}, ORIGINAL
            return 200, {}, json.dumps({'id': recovery.REMOTE_ID, 'status': 'completed'}).encode()
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': 'test-only-not-a-live-key'}):
            source = recovery.recover_original(self.root / 'provider', request_fn=transport)
        self.assertEqual(source.read_bytes(), ORIGINAL)
        self.assertEqual(requests, [('GET', recovery.BASE + '/videos/' + recovery.REMOTE_ID),
                                    ('GET', recovery.BASE + '/videos/' + recovery.REMOTE_ID + '/content')])

    def test_transport_refuses_every_post_and_other_task_before_network(self):
        sent = []
        transport = recovery.ReadOnlyVideoTransport(lambda *args, **kwargs: sent.append(args))
        for request in [Request(recovery.BASE + '/videos', data=b'{}', method='POST'),
                        Request(recovery.BASE + '/videos/' + recovery.REMOTE_ID, method='POST'),
                        Request(recovery.BASE + '/videos/another-task'),
                        Request('https://other.example/video.mp4')]:
            with self.subTest(url=request.full_url), self.assertRaises(VideoError):
                transport(request, timeout=10, max_bytes=1000)
        self.assertEqual(sent, [])

    def test_unavailable_original_cannot_fall_back_to_generation(self):
        requests = []
        def transport(request, **options):
            requests.append(request.get_method())
            return 200, {}, json.dumps({'id': recovery.REMOTE_ID, 'status': 'expired'}).encode()
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': 'test-only-not-a-live-key'}), self.assertRaises(PipelineError):
            recovery.recover_original(self.root / 'expired', request_fn=transport)
        self.assertEqual(requests, ['GET'])

    def test_expired_content_returns_safe_reason_without_another_request(self):
        calls = []
        def transport(request, **options):
            calls.append((request.get_method(), request.full_url))
            return 404, {}, b'private provider diagnostic'
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': 'test-only-not-a-live-key'}), self.assertRaises(PipelineError) as error:
            recovery.recover_original(self.root / 'gone', request_fn=transport)
        self.assertEqual(error.exception.code, 'original_not_available')
        self.assertNotIn('private provider', str(error.exception))
        self.assertEqual(calls, [('GET', recovery.BASE + '/videos/' + recovery.REMOTE_ID)])

    def test_replacement_preserves_old_media_timestamps_and_unrelated_records_but_resets_approval(self):
        old_revision = self.row['revision']
        self.row['approval'] = {'status': 'approved', 'sha256': self.old_sha}
        result = self.run_recovery()
        catalog = json.loads(self.catalog_path.read_text())
        old = next(f for f in catalog['items'] if f['id'] == recovery.OLD_ID)
        new = next(f for f in catalog['items'] if f.get('sha256') == result['sha256'])
        self.assertTrue(old['hidden'])
        self.assertEqual(old['superseded_by'], new['id'])
        self.assertEqual(new['supersedes'], old['id'])
        self.assertEqual((self.site / self.old_path).read_bytes(), OLD_BYTES)
        self.assertEqual(new['created_at'], self.stamp)
        self.assertEqual(new['generated_at'], self.stamp)
        self.assertGreater(new['revised_at'], self.stamp)
        self.assertFalse(new['subtitles'])
        self.assertFalse(new['text_overlay'])
        self.assertEqual(new['caption'], self.old['caption'])
        self.assertEqual(new['hashtags'], self.old['hashtags'])
        self.assertEqual(new['shots'][0]['overlay'], '')
        self.assertEqual(old['shots'][0]['overlay'], 'Old burned-in text')
        self.assertEqual(self.row['agent_plan']['shots'][0]['overlay'], '')
        self.assertEqual(self.row['approval'], {'status': 'pending'})
        self.assertEqual(self.row['status'], 'pending_review')
        self.assertNotEqual(self.row['revision'], old_revision)
        self.assertEqual(self.row['generated_at'], self.stamp)
        self.assertEqual(self.document['items'][1], self.other_row)
        self.assertIn(self.unrelated_film, catalog['items'])
        self.assertEqual(len(self.saved), 1)

    def test_repeat_has_no_network_no_reedit_and_preserves_subsequent_human_review(self):
        self.run_recovery()
        approve(self.row, self.row['revision'], self.row['caption'], '#Matthew #HandDance', 'owner')
        reviewed = copy.deepcopy(self.document)
        result = self.run_recovery(downloader=lambda *_: self.fail('Repeat must not download'),
                                   editor=lambda *_: self.fail('Repeat must not edit'))
        self.assertFalse(result['changed'])
        self.assertTrue(approved_content(self.row))
        self.assertEqual(self.document, reviewed)
        self.assertEqual(len(self.saved), 1)

    def test_wrong_remote_identity_or_inflight_upload_stops_before_download(self):
        for field, value in [('remote_id', 'different-id'), ('source_photo_sha256', ['0'*64]),
                             ('model', 'another-model'), ('upload_reserved', True)]:
            original = copy.deepcopy(self.row)
            self.row[field] = value
            with self.subTest(field=field), self.assertRaises(PipelineError):
                self.run_recovery()
            self.row.clear()
            self.row.update(original)
        self.assertEqual(self.downloads, 0)
        self.assertEqual(self.saved, [])

    def test_failed_download_never_hides_old_film_or_changes_review(self):
        before = copy.deepcopy(self.document)
        manifest = self.catalog_path.read_bytes()
        def fail(*args):
            raise VideoError('expired provider content', 404)
        with self.assertRaises(VideoError):
            self.run_recovery(downloader=fail)
        self.assertEqual(self.document, before)
        self.assertEqual(self.catalog_path.read_bytes(), manifest)
        self.assertEqual(self.saved, [])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg required')
    def test_actual_export_has_only_video_and_no_overlay_inputs(self):
        source, final = self.root / 'source.mp4', self.root / 'clean.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=180x320:r=30',
                        '-t', '6', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(source)],
                       check=True, capture_output=True, timeout=30)
        calls = []
        run = subprocess.run
        def record(args, **kwargs):
            calls.append(args)
            return run(args, **kwargs)
        with patch.object(recovery.subprocess, 'run', side_effect=record):
            recovery.edit_without_text(source, final)
        edit = next(args for args in calls if args[0] == 'ffmpeg')
        self.assertEqual(edit.count('-i'), 1)
        self.assertIn('-sn', edit)
        self.assertNotIn('overlay', ' '.join(edit))
        self.assertNotIn('drawtext', ' '.join(edit))
        info = json.loads(run(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_type',
                              '-of', 'json', str(final)], check=True, capture_output=True, text=True).stdout)
        self.assertEqual([s['codec_type'] for s in info['streams']], ['video'])


if __name__ == '__main__':
    unittest.main()

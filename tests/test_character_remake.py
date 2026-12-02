import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import run_character_remake as remake
from scripts.pipeline_state import PipelineError, approve, approved_content


MP4 = b'\x00\x00\x00\x18ftypisom' + b'0' * 100
PHOTO = b'\x89PNG\r\n\x1a\nverified Matthew photo'
PLAN = {'title': 'Matthew keeps the beat', 'hook': 'Your turn', 'caption': 'Matthew makes it look easy.',
        'hashtags': ['#Matthew', '#VirtualIdol', '#HandDance'], 'shots': [
            {'framing': 'wide', 'overlay': 'Your turn', 'action': 'Preserve the first two seconds of the clay motion.'},
            {'framing': 'medium', 'overlay': '', 'action': 'Preserve the next two seconds of the clay motion.'},
            {'framing': 'wide', 'overlay': 'Call me', 'action': 'Preserve the final two seconds of the clay motion.'}]}


class CharacterRemakeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir='/private/tmp' if Path('/private/tmp').exists() else None)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.site = self.root / 'site'
        (self.site / 'data').mkdir(parents=True)
        (self.site / 'generated').mkdir()
        self.request = {'schema_version': 1, 'request_id': 'matthew-bizzyboom-20261201',
                        'source_film_id': remake.SOURCE_FILM, 'character_asset_id': remake.CHARACTER_ID,
                        'allow_paid': True, 'model': remake.MODEL, 'planner_model': remake.PLANNER_MODEL}
        self.image = self.root / 'matthew.png'
        self.image.write_bytes(PHOTO)
        self.character = {'id': remake.CHARACTER_ID, 'name': '全身立绘', 'character_group': 'Matthew',
                          'image_url': 'https://raw.githubusercontent.com/yjr927/idore_tools/' + 'a'*40 + '/material-archive/matthew.png',
                          'sha256': hashlib.sha256(PHOTO).hexdigest(), 'bytes': len(PHOTO), 'material_group': 'male',
                          'cast_type': 'solo', 'enabled': True, 'auto_match_eligible': True, 'auto_match_blockers': [],
                          'asset_kind': 'single_character', 'role_id': 'matthew'}
        self.document = {'schema_version': 1, 'items': [], 'connections': {}}
        self.saves = []
        self.write('creations.json', {'schema_version': 1, 'items': []})
        from scripts.generation_policy import DEFAULT
        self.write('generation-policy.json', copy.deepcopy(DEFAULT))
        self.calls = {'planner': 0, 'submit': 0, 'recover': 0}

    def write(self, name, value):
        (self.site / 'data' / name).write_text(json.dumps(value))

    def save(self, doc):
        self.saves.append(copy.deepcopy(doc))

    def verifier(self, site, request, scratch):
        clay = scratch / 'clay.mp4'
        clay.write_bytes(MP4)
        return copy.deepcopy(self.character), self.image, clay

    def planner(self, *args):
        self.calls['planner'] += 1
        # Reservation must have been durably saved before any paid inference.
        self.assertTrue(self.saves[-1]['items'][0]['plan_reserved_at'])
        return copy.deepcopy(PLAN)

    def renderer(self, document, row, character, scratch):
        if row.get('remote_id'):
            self.calls['recover'] += 1
        else:
            self.calls['submit'] += 1
            row.update(remote_id='saved-provider-task', submission_reserved=True)
            self.save(document)
        movie = scratch / 'motion.mp4'
        movie.write_bytes(MP4)
        return movie

    def editor(self, source, shots, destination):
        destination.write_bytes(source.read_bytes())

    def archiver(self, site, videos, run, repository):
        content, model = videos[0]
        sha = hashlib.sha256(content).hexdigest()
        relative = 'generated/video-' + sha[:24] + '.mp4'
        (site / relative).write_bytes(content)
        self.write('creations.json', {'schema_version': 1, 'items': [
            {'id': 'video-' + sha[:24], 'sha256': sha, 'video_path': relative,
             'poster_path': relative[:-4] + '.jpg', 'kind': 'character', 'model': model}]})

    def run_one(self, **kwargs):
        defaults = dict(planner=self.planner, renderer=self.renderer, editor=self.editor,
                        verifier=self.verifier, archiver=self.archiver)
        defaults.update(kwargs)
        return remake.run_remake(self.document, self.request, self.site, '123', self.save, **defaults)

    def test_completed_film_is_reviewable_and_never_marks_trend_or_sends(self):
        row = self.run_one()
        self.assertEqual(row['status'], 'pending_review')
        self.assertEqual(row['character'], 'Matthew')
        self.assertEqual(row['generation_method'], 'character_remake')
        self.assertFalse(row['trend_verified'])
        self.assertEqual(row['motion_reference_method'], 'archived_clay')
        self.assertEqual(row['approval'], {'status': 'pending'})
        self.assertNotIn('delivery', row)
        self.assertEqual(self.calls, {'planner': 1, 'submit': 1, 'recover': 0})
        film = remake.read(self.site / 'data/creations.json')['items'][0]
        self.assertEqual(film['hashtags'], PLAN['hashtags'])
        self.assertEqual(film['remake_request_id'], self.request['request_id'])
        approve(row, row['revision'], row['caption'], ' '.join(PLAN['hashtags']), 'owner')
        self.assertTrue(approved_content(row))
        self.run_one(attempt=2, verifier=lambda *args: self.fail('Completed job must not access provider inputs'))
        self.assertTrue(approved_content(row), 'Rerun must preserve existing human approval')
        self.assertEqual(self.calls['submit'], 1)

    def test_edit_failure_recovers_only_remote_job_and_saved_plan(self):
        def fail(*args):
            raise RuntimeError('Editor unavailable')
        with self.assertRaises(RuntimeError):
            self.run_one(editor=fail)
        self.assertEqual(self.document['items'][0]['remote_id'], 'saved-provider-task')
        result = self.run_one(attempt=2)
        self.assertEqual(result['status'], 'pending_review')
        self.assertEqual(self.calls, {'planner': 1, 'submit': 1, 'recover': 1})

    def test_planning_lost_reply_never_submits_twice(self):
        def lost(*args):
            self.calls['planner'] += 1
            raise OSError('lost response')
        with self.assertRaises(OSError):
            self.run_one(planner=lost)
        with self.assertRaisesRegex(PipelineError, '重复付费'):
            self.run_one()
        self.assertEqual(self.calls, {'planner': 1, 'submit': 0, 'recover': 0})

    def test_rerun_without_remote_id_cannot_start_paid_work(self):
        with self.assertRaises(PipelineError) as error:
            self.run_one(attempt=2)
        self.assertEqual(error.exception.code, 'retry_blocked')
        self.assertFalse(self.saves)
        self.assertEqual(self.calls['planner'], 0)

    def test_ambiguous_video_submit_cannot_start_another_post(self):
        def uncertain(doc, row, character, scratch):
            row['submission_reserved'] = True
            self.save(doc)
            raise PipelineError('submission_uncertain', 'Provider reply lost')
        with self.assertRaises(PipelineError):
            self.run_one(renderer=uncertain)
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': 'test-not-a-live-key'}):
            with self.assertRaises(PipelineError) as error:
                self.run_one(renderer=remake.render_motion_file)
        self.assertEqual(error.exception.code, 'submission_uncertain')
        self.assertEqual(self.calls['planner'], 1)

    def test_changed_identity_blocks_remote_recovery(self):
        with self.assertRaises(RuntimeError):
            self.run_one(editor=lambda *a: (_ for _ in ()).throw(RuntimeError()))
        self.character['sha256'] = '0'*64
        with self.assertRaises(PipelineError) as error:
            self.run_one(attempt=2)
        self.assertEqual(error.exception.code, 'request_changed')
        self.assertEqual(self.calls['recover'], 0)

    def test_request_cannot_select_another_model_reference_or_unpaid_flag(self):
        for key, value in [('model', 'another/model'), ('source_film_id', '../other'),
                           ('character_asset_id', 'kai'), ('allow_paid', False), ('schema_version', True)]:
            with self.subTest(key=key), self.assertRaises(PipelineError):
                remake.validate_request(dict(self.request, **{key: value}))

    def test_corrupted_character_and_clay_block_before_provider(self):
        source_sha = hashlib.sha256(MP4).hexdigest()
        self.write('creations.json', {'items': [{'id': remake.SOURCE_FILM, 'sha256': source_sha,
            'video_path': 'generated/' + remake.SOURCE_FILM + '.mp4', 'material_group': 'male', 'cast_type': 'solo'}]})
        (self.site / ('generated/' + remake.SOURCE_FILM + '.mp4')).write_bytes(MP4)
        self.write('characters.json', {'items': [self.character]})
        with patch.object(remake, 'SOURCE_SHA', source_sha), patch.object(remake, 'source_file', return_value=self.image):
            self.image.write_bytes(b'tampered')
            with self.assertRaises(PipelineError) as error:
                remake.verified_inputs(self.site, self.request, self.root, fetch_clay=lambda: self.fail('Must not fetch clay'))
            self.assertEqual(error.exception.code, 'media_integrity_failed')
            self.image.write_bytes(PHOTO)
            with self.assertRaises(PipelineError) as error:
                remake.verified_inputs(self.site, self.request, self.root, fetch_clay=lambda: MP4)
            self.assertEqual(error.exception.code, 'media_integrity_failed')

    def test_symlink_and_digest_mismatch_cannot_pass_archive_integrity(self):
        other = self.root / 'link.png'
        other.symlink_to(self.image)
        for path, sha in [(other, hashlib.sha256(PHOTO).hexdigest()), (self.image, '0'*64)]:
            with self.assertRaises(PipelineError):
                remake.verified_file(path, sha, 1024)

    def test_plan_rejects_missing_shots_invalid_tags_or_secret_echo(self):
        for change in [{'shots': PLAN['shots'][:2]}, {'hashtags': ['#Matthew', '#Matthew', '#Test']},
                       {'caption': 'A secret-token-123 appears'}]:
            with self.assertRaises(PipelineError):
                remake.validate_plan(dict(PLAN, **change), key='secret-token-123')

    def test_internal_motion_reference_cannot_become_viewer_copy(self):
        variants = [dict(PLAN, caption='Matthew keeps it clean and steady with this faceless clay dance remake.'),
                    dict(PLAN, title='Matthew performs a clay dance'),
                    dict(PLAN, hook='Inside the production workflow')]
        for tag in ('#ClayDance', '#FacelessDance', '#WorkFlow', '#WhiteModelDance', '#MotionReference'):
            variants.append(dict(PLAN, hashtags=['#Matthew', '#VirtualIdol', tag]))
        for plan in variants:
            with self.subTest(plan=plan), self.assertRaises(PipelineError) as error:
                remake.validate_plan(plan)
            self.assertEqual(error.exception.code, 'invalid_plan')
        # This is still useful information for the editor, outside viewer copy.
        normalized = remake.validate_plan(copy.deepcopy(PLAN))
        self.assertEqual(normalized['caption'], PLAN['caption'])
        self.assertEqual([shot['overlay'] for shot in normalized['shots']], ['', '', ''])

    def test_saved_overlay_text_is_removed_without_blocking_recovery(self):
        old = copy.deepcopy(PLAN)
        old['shots'][1]['overlay'] = 'A face-less dance'
        normalized = remake.validate_plan(old)
        self.assertEqual(normalized['caption'], old['caption'])
        self.assertEqual(normalized['hashtags'], old['hashtags'])
        self.assertEqual([s['overlay'] for s in normalized['shots']], ['', '', ''])
        self.assertEqual(old['shots'][1]['overlay'], 'A face-less dance')

    def test_reference_copy_failure_stops_video_without_repeating_paid_planning(self):
        def reference_caption(*args):
            plan = self.planner(*args)
            plan['caption'] = 'Matthew keeps it clean and steady with this faceless clay dance remake.'
            return plan
        with self.assertRaises(PipelineError) as error:
            self.run_one(planner=reference_caption)
        self.assertEqual(error.exception.code, 'invalid_plan')
        with self.assertRaises(PipelineError) as retry:
            self.run_one()
        self.assertEqual(retry.exception.code, 'submission_uncertain')
        self.assertEqual(self.calls, {'planner': 1, 'submit': 0, 'recover': 0})


if __name__ == '__main__':
    unittest.main()

import copy
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock
from types import SimpleNamespace

from scripts import duo_generation as duo
from scripts.extract_duo_motion_pose import DuoTracker, finalize_duo_motion
from scripts.extract_motion_pose import ExtractionError
from scripts.generation_policy import DEFAULT
from scripts.duo_motion_windows import MOTION_REVISION
from scripts.pipeline_state import PipelineError, approve, approved_content

MP4 = b'\x00\x00\x00\x18ftypisom' + b'0' * 100
PLAN = {'caption': 'Matthew and Lumen have the timing down.', 'hook': 'Two different moves, one beat.',
        'hashtags': ['#Matthew', '#Lumen', '#VirtualIdol', '#DuoDance']}


def tracked_motion(start=6):
    tracker, raw = DuoTracker(), [[], []]
    for i in range(144):
        bodies = []
        for role, x in enumerate((.28, .72)):
            joints = {'head_center': [x, .2, 0, .95]}
            for side, sign in [('left', -1), ('right', 1)]:
                for name, y in [('shoulder', .3), ('elbow', .42), ('wrist', .54),
                                ('hip', .58), ('knee', .74), ('ankle', .9)]:
                    wave = .03 * math.sin(i / 10 + role * 1.7) if name == 'wrist' else 0
                    joints[side + '_' + name] = [x + sign * .04, y + sign * wave, .02, .95]
            bodies.append(joints)
        for track, body in zip(raw, tracker.step(bodies, i)):
            track.append({'body': body, 'hands': {'left': None, 'right': None}})
    motion = finalize_duo_motion(raw, tracker, source_fps=30)
    motion['quality'].update(source_start_seconds=float(start), source_start_frame=round(start * 30),
                             window_duration_seconds=6)
    return motion


class DuoGenerationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.site = self.root / 'site'
        (self.site / 'data').mkdir(parents=True)
        (self.site / 'characters').mkdir()
        (self.site / 'generated').mkdir()
        policy = dict(DEFAULT, duo_generation_status='enabled', duo_character_groups=['Matthew', 'Lumen'])
        (self.site / 'data/generation-policy.json').write_text(json.dumps(policy))
        (self.site / 'data/creations.json').write_text('{"schema_version":1,"items":[]}')
        self.cast, fixed = [], []
        for name, ident, _ in duo.CAST:
            photo = self.site / 'characters' / (name + '.png')
            photo.write_bytes(b'\x89PNG\r\n\x1a\n' + name.encode() * 8)
            sha = hashlib.sha256(photo.read_bytes()).hexdigest()
            self.cast.append({'id': ident, 'name': name, 'character_group': name, 'cast_type': 'solo',
                'material_group': 'male', 'enabled': True, 'auto_match_eligible': True,
                'canonical_for_role': True, 'auto_match_blockers': [], 'asset_kind': 'single_character',
                'sha256': sha, 'image_url': 'https://raw.githubusercontent.com/yjr927/idore_tools/'
                    + 'a'*40 + '/site/characters/' + name + '.png'})
            fixed.append((name, ident, sha))
        self.addCleanup(patch.stopall)
        patch.object(duo, 'CAST', fixed).start()
        patch.object(duo, 'probe', return_value=(6., '576p', '9:16')).start()
        self.source = {'id': 'tiktok-7712632646970494222',
            'url': 'https://www.tiktok.com/@original/video/7712632646970494222',
            'title': 'Two dancers', 'participant_count': 2, 'original_watched': True,
            'kind': 'hands', 'checks': {'solo': False, 'fixed_camera': True, 'repetitive': None},
            'motion_summary': 'Two visible dancers with independent gestures in a fixed wide view.',
            'recreation_notes': 'Two separated bodies and clear visible arm actions.', 'source_kind': 'chatgpt_work',
            'material_group': 'unknown', 'transformation': 'unknown',
            'related_videos': [{'url': f'https://www.tiktok.com/@peer{i}/video/771263264697049422{i}',
                'original_watched': True, 'same_pattern': True, 'note': 'Same visible choreography.'} for i in (3, 4)]}
        self.document, self.saved = {'items': []}, []
        self.calls = {'clay': 0, 'plan': 0, 'submit': 0, 'recover': 0}
        self.order = []
        self.wardrobe = patch('scripts.wardrobe_generation.prepare_wardrobe', side_effect=self.prepare_wardrobe).start()
        self.wardrobe_validation = patch('scripts.wardrobe_generation.validate_wardrobe_references',
            side_effect=lambda row, cast, **kwargs: row['wardrobe_references']).start()

    def prepare_wardrobe(self, document, row, source, cast, scratch, save, **kwargs):
        if row.get('wardrobe_references'):
            return row['wardrobe_references']
        self.order.append('wardrobe')
        row['wardrobe_reserved_at'] = 'fixture-paid-once'
        row['wardrobe_binding'] = {'source_id': source['id'], 'original_ids': [c['id'] for c in cast]}
        row['wardrobe_binding_sha256'] = 'c' * 64
        refs = []
        for i, character in enumerate(cast):
            path = 'generated/wardrobe-' + character['name'].lower() + '.png'
            content = b'\x89PNG\r\n\x1a\n' + (character['name'] + ' new clothes').encode() * 3
            (self.site / path).write_bytes(content)
            refs.append({'character_id': character['id'], 'name': character['name'],
                'original_sha256': character['sha256'], 'image_path': path,
                'pinned_image_url': 'https://raw.githubusercontent.com/yjr927/idore_tools/' + 'b' * 40 + '/site/' + path,
                'sha256': hashlib.sha256(content).hexdigest(), 'track_id': ['left_start', 'right_start'][i]})
        row['wardrobe_references'] = refs
        save(document)
        return refs

    def prepare_window(self, document, row, source, scratch, save):
        self.order.append('window')
        path = scratch / 'private-original.mp4'
        path.write_bytes(MP4 + b'original')
        window = {'source_sha256': hashlib.sha256(path.read_bytes()).hexdigest(), 'start_seconds': 6.0, 'duration': 6}
        row.setdefault('wardrobe_source_window', window)
        self.assertEqual(row['wardrobe_source_window'], window)
        save(document)
        return {'original': path, 'motion': tracked_motion(), 'window': window}

    def legacy_motion_failure(self, reason):
        row = {'id': 'duo-2026-12-02-morning', 'sequence_slot': '2026-12-02-morning',
            'source_id': self.source['id'], 'source_snapshot': copy.deepcopy(self.source),
            'generation_method': duo.METHOD, 'status': 'needs_attention', 'stage': 'motion',
            'error_code': reason, 'motion_revision': MOTION_REVISION}
        self.document['items'] = [row]
        return row

    def save(self, document):
        self.saved.append(copy.deepcopy(document))
        return 'b' * 40

    def prepare(self, source, scratch, *, cache):
        self.calls['clay'] += 1
        self.order.append('clay')
        path = scratch / 'clay.mp4'
        path.write_bytes(MP4)
        return path, copy.deepcopy(cache['motion'])

    def plan(self, cast, photos, clay, row):
        self.calls['plan'] += 1
        self.assertEqual(len(photos), 2)
        self.assertTrue(self.saved[-1]['items'][0]['plan_reserved_at'])
        self.assertIn('/' + 'b'*40 + '/site/generated/clay-duo-', row['clay_reference_url'])
        self.assertEqual(row['clay_quality']['validated_schema_version'], 2)
        return copy.deepcopy(PLAN)

    def render(self, document, row, cast, scratch, save):
        self.calls['recover' if row.get('remote_id') else 'submit'] += 1
        self.order.append('recover' if row.get('remote_id') else 'video')
        row.update(remote_id='saved-duo-task', submission_reserved=True)
        save(document)
        movie = scratch / 'motion.mp4'
        movie.write_bytes(MP4 + b'generated')
        return movie

    def edit(self, movie, shots, target):
        self.assertEqual(shots, [{'framing': 'wide', 'overlay': ''}] * 3)
        target.write_bytes(movie.read_bytes())

    def archive(self, site, videos, run, repository):
        raw, model = videos[0]
        sha = hashlib.sha256(raw).hexdigest()
        path = 'generated/video-' + sha[:24] + '.mp4'
        (site / path).write_bytes(raw)
        (site / (path[:-4] + '.jpg')).write_bytes(b'fixture poster')
        (site / 'data/creations.json').write_text(json.dumps({'schema_version': 1, 'items': [
            {'id': 'video-' + sha[:24], 'sha256': sha, 'video_path': path, 'poster_path': path[:-4] + '.jpg',
             'kind': 'character', 'model': model, 'created_at': run['updated_at'],
             'workflow_url': 'https://github.com/' + repository + '/actions/runs/' + str(run['id'])}]}))

    def produce(self, **kwargs):
        options = {'planner': self.plan, 'motion_preparer': self.prepare, 'video_renderer': self.render,
                   'editor': self.edit, 'archiver': self.archive, 'window_preparer': self.prepare_window}
        options.update(kwargs)
        return duo.produce_duo(self.document, self.source, self.cast, self.site, '123', self.save,
                               '2026-12-02-morning', **options)

    def test_wardrobe_precedes_independent_clay_and_video_and_final_is_reviewable(self):
        row = self.produce()
        self.assertEqual(row['id'], 'duo-2026-12-02-morning-7712632646970494222')
        self.assertEqual(row['status'], 'pending_review')
        self.assertEqual(row['source_roles'], ['Matthew', 'Lumen'])
        self.assertEqual(row['identity_mapping'], {'left_start': 'Matthew', 'right_start': 'Lumen'})
        self.assertEqual(row['source_transformation'], 'unknown')
        self.assertEqual((row['cast_type'], row['participant_count']), ('group', 2))
        self.assertTrue(row['trend_verified'])
        self.assertFalse(row['subtitles'])
        self.assertNotIn('delivery', row)
        self.assertEqual(self.calls, {'clay': 1, 'plan': 1, 'submit': 1, 'recover': 0})
        self.assertEqual(self.order, ['window', 'wardrobe', 'clay', 'video'])
        film = json.loads((self.site / 'data/creations.json').read_text())['items'][0]
        self.assertEqual(film['generation_method'], 'duo_motion')
        self.assertEqual(film['hashtags'], PLAN['hashtags'])
        for field in ('wardrobe_binding', 'wardrobe_binding_sha256', 'wardrobe_references', 'clay_reference_url', 'wardrobe_source_window'):
            self.assertEqual(film[field], row[field])
        self.assertNotIn('wardrobe_state', film)
        approve(row, row['revision'], row['caption'], ' '.join(PLAN['hashtags']), 'owner')
        self.produce()
        self.assertTrue(approved_content(row))
        self.assertEqual(self.calls['submit'], 1)

    def test_duplicate_single_track_is_rejected_before_planner_or_video(self):
        def duplicated(source, scratch, *, cache):
            path, data = self.prepare(source, scratch, cache=cache)
            data['tracks'][1]['frames'] = copy.deepcopy(data['tracks'][0]['frames'])
            return path, data
        with self.assertRaises(ValueError):
            self.produce(motion_preparer=duplicated)
        self.assertEqual(self.calls['plan'], 0)
        self.assertEqual(self.calls['submit'], 0)
        self.assertNotIn('clay_reference_url', self.document['items'][0])

    def test_new_motion_failure_preserves_paid_wardrobe_and_is_not_a_free_retry(self):
        from scripts.run_duo_motion import motion_failed_before_payment, pending_duo
        def failed(*args, **kwargs):
            raise ExtractionError('duo_no_clear_window')
        with self.assertRaises(ExtractionError):
            self.produce(motion_preparer=failed)
        row = self.document['items'][0]
        self.assertTrue(row['wardrobe_reserved_at'])
        self.assertFalse(motion_failed_before_payment(row))
        row['motion_revision'] = 'older-revision'
        self.assertIsNone(pending_duo(self.document))
        before = copy.deepcopy(row)
        with self.assertRaises(PipelineError) as caught:
            self.produce()
        self.assertEqual(caught.exception.code, 'motion_attempt_finalized')
        self.assertEqual(row, before)
        self.assertEqual(self.wardrobe.call_count, 1)
        self.assertEqual(self.calls['submit'], 0)

    def test_wardrobe_failure_stays_in_wardrobe_stage_and_precedes_clay_or_video(self):
        def fail(document, row, *args, **kwargs):
            row.update(stage='wardrobe', wardrobe_reserved_at='reserved')
            raise PipelineError('wardrobe_submission_uncertain', 'Saved claim without a confirmed result.')
        self.wardrobe.side_effect = fail
        with self.assertRaises(PipelineError):
            self.produce()
        self.assertEqual(self.document['items'][0]['stage'], 'wardrobe')
        self.assertEqual(self.calls, {'clay': 0, 'plan': 0, 'submit': 0, 'recover': 0})

    def test_free_window_is_locked_before_wardrobe_and_retry_cannot_reselect_or_change_source_bytes(self):
        row = {'id': 'window-test', 'source_id': self.source['id']}
        document = {'items': [row]}
        raw = MP4 + b'original'
        def download(url, path):
            path.write_bytes(raw)
            return {'verified': True, 'sha256': hashlib.sha256(raw).hexdigest()}
        with patch('scripts.resolve_tiktok_reference.resolve_tiktok_reference',
                return_value=SimpleNamespace(video_id=self.source['id'][7:], url='https://example.com/source.mp4')), \
                patch('scripts.prepare_motion_source.download_reference', side_effect=download), \
                patch('scripts.duo_motion_windows.select_duo_window', return_value=tracked_motion(6)) as select, \
                patch('scripts.extract_duo_motion_pose.extract_duo_motion', return_value=tracked_motion(6)) as extract:
            first = duo.prepare_duo_source_window(document, row, self.source, self.root, self.save)
            self.assertEqual(row['wardrobe_source_window'], first['window'])
            self.assertEqual(self.saved[-1]['items'][0]['wardrobe_source_window'], first['window'])
            self.assertEqual(row['stage'], 'wardrobe')
            self.assertNotIn('clay_path', row)
            self.assertNotIn('wardrobe_reserved_at', row)
            row['wardrobe_reserved_at'] = 'outfits-already-paid'
            duo.prepare_duo_source_window(document, row, self.source, self.root, self.save)
            select.assert_called_once()
            self.assertEqual(extract.call_args.kwargs, {'start_seconds': 6.0})
            raw += b'changed-source'
            with self.assertRaises(PipelineError) as caught:
                duo.prepare_duo_source_window(document, row, self.source, self.root, self.save)
            self.assertEqual(caught.exception.code, 'clay_integrity_failed')
            extract.assert_called_once()
        self.wardrobe.assert_not_called()

    def test_wardrobe_vision_starts_at_exact_selected_pose_frame_and_returns_full_source_hash(self):
        row = {}
        cache = self.prepare_window({'items': [row]}, row, self.source, self.root, self.save)
        jpeg = b'\xff\xd8\xfffirst-window-frame\xff\xd9'
        with patch.object(duo.subprocess, 'run', side_effect=[SimpleNamespace(stdout=b''), SimpleNamespace(stdout=jpeg)]) as process, \
                patch('scripts.pipeline_copy.extract_frames', return_value=['near-start', 'two', 'four', 'end']) as frames:
            result = duo.load_wardrobe_window(self.source, self.root, {}, cache)
        crop = process.call_args_list[0].args[0]
        self.assertEqual(crop[crop.index('-vf') + 1], 'trim=start_frame=180,setpts=PTS-STARTPTS')
        self.assertEqual(crop[crop.index('-t') + 1], '6')
        self.assertEqual(frames.call_args.args[0], self.root / 'private-wardrobe-window.mp4')
        import base64
        self.assertEqual(result['frames'][0], 'data:image/jpeg;base64,' + base64.b64encode(jpeg).decode())
        self.assertEqual(result['frames'][1:], ['two', 'four', 'end'])
        self.assertEqual(result['sha256'], cache['window']['source_sha256'])

    def test_clay_cannot_switch_to_a_later_window_after_outfits_were_generated(self):
        def changed(source, scratch, *, cache):
            path, motion = self.prepare(source, scratch, cache=cache)
            motion['quality']['source_start_seconds'] = 15.0
            return path, motion
        with self.assertRaises(PipelineError) as caught:
            self.produce(motion_preparer=changed)
        self.assertEqual(caught.exception.code, 'clay_integrity_failed')
        self.assertEqual(self.order, ['window', 'wardrobe', 'clay'])
        self.assertEqual(self.document['items'][0]['wardrobe_source_window']['start_seconds'], 6.0)
        self.assertEqual(self.calls['plan'], 0)
        self.assertEqual(self.calls['submit'], 0)

    def test_free_window_failure_never_starts_wardrobe_or_white_model_rendering(self):
        def unavailable(document, row, *args):
            row.update(stage='wardrobe', motion_revision=MOTION_REVISION)
            raise ExtractionError('duo_no_clear_window')
        with self.assertRaises(ExtractionError):
            self.produce(window_preparer=unavailable)
        self.wardrobe.assert_not_called()
        self.assertEqual(self.calls, {'clay': 0, 'plan': 0, 'submit': 0, 'recover': 0})

    def test_new_source_after_legacy_unpaid_motion_failure_keeps_old_row_and_uses_own_id(self):
        rejected = self.legacy_motion_failure('duo_no_clear_window')
        original = copy.deepcopy(rejected)
        self.source = dict(self.source, id='tiktok-7712632646970494229',
            url='https://www.tiktok.com/@original/video/7712632646970494229')
        result = self.produce()
        self.assertEqual(result['id'], 'duo-2026-12-02-morning-7712632646970494229')
        self.assertEqual(result['status'], 'pending_review')
        self.assertEqual(rejected, original)
        self.assertEqual(len(self.document['items']), 2)
        self.assertIs(self.produce(), result)
        self.assertEqual(self.calls['submit'], 1)
        # A later extractor revision cannot reclaim the slot from its replacement.
        rejected.update(error_code='duo_performer_tracking_lost', motion_revision='previous-version')
        self.source = copy.deepcopy(rejected['source_snapshot'])
        before = copy.deepcopy(self.document)
        with self.assertRaises(PipelineError) as caught:
            self.produce()
        self.assertEqual(caught.exception.code, 'slot_occupied')
        self.assertEqual(self.document, before)

    def test_same_source_finalized_motion_attempt_is_not_restarted_or_moved_to_a_new_slot(self):
        def failed(*args, **kwargs):
            raise ExtractionError('duo_performer_tracking_lost')
        self.legacy_motion_failure('duo_performer_tracking_lost')
        before = copy.deepcopy(self.document)
        with self.assertRaises(PipelineError) as caught:
            self.produce()
        self.assertEqual(caught.exception.code, 'motion_attempt_finalized')
        with self.assertRaises(PipelineError) as moved:
            duo.produce_duo(self.document, self.source, self.cast, self.site, '123', self.save,
                            '2026-12-02-afternoon', motion_preparer=failed)
        self.assertEqual(moved.exception.code, 'source_already_attempted')
        self.assertEqual(self.document, before)
        self.assertEqual(self.calls['submit'], 0)
        # A deliberately deployed new extraction revision retains the existing
        # one-time retry path and its request identity.
        previous = self.document['items'][0]
        previous['motion_revision'] = 'previous-extractor-version'
        self.assertIs(self.produce(), previous)
        self.assertEqual(previous['status'], 'pending_review')
        self.assertEqual(self.calls['submit'], 1)

    def test_new_source_cannot_replace_unknown_or_paid_failure_in_same_slot(self):
        old = {'id': 'duo-2026-12-02-morning', 'generation_method': 'duo_motion',
            'sequence_slot': '2026-12-02-morning', 'source_id': 'tiktok-7712632646970494229',
            'status': 'needs_attention', 'stage': 'motion', 'error_code': 'duo_no_clear_window'}
        for change in ({'error_code': 'duo_failed'}, {'plan_reserved_at': 'reserved'},
                       {'agent_plan': PLAN}, {'submission_reserved': True}, {'remote_id': 'paid-task'},
                       {'wardrobe_reserved_at': 'paid-clothes'},
                       {'generation_method': 'agent_motion', 'plan_reserved_at': 'reserved'}):
            with self.subTest(change=change):
                self.document = {'items': [dict(old, **change)]}
                before = copy.deepcopy(self.document)
                with self.assertRaises(PipelineError) as caught:
                    self.produce()
                self.assertEqual(caught.exception.code, 'slot_occupied')
                self.assertEqual(self.document, before)
        self.assertEqual(self.calls['submit'], 0)

    def test_legacy_paid_row_recovers_and_duplicate_slot_source_rows_are_rejected(self):
        def failed(*args):
            raise RuntimeError('Edit unavailable')
        with self.assertRaises(RuntimeError):
            self.produce(editor=failed)
        existing = self.document['items'][0]
        existing['id'] = 'duo-2026-12-02-morning'
        self.document['items'].append(copy.deepcopy(existing))
        before = copy.deepcopy(self.document)
        with self.assertRaises(PipelineError) as caught:
            self.produce()
        self.assertEqual(caught.exception.code, 'request_collision')
        self.assertEqual(self.document, before)
        self.document['items'].pop()
        self.assertIs(self.produce(), existing)
        self.assertEqual(existing['id'], 'duo-2026-12-02-morning')
        self.assertEqual(existing['status'], 'pending_review')
        self.assertEqual(self.calls, {'clay': 1, 'plan': 1, 'submit': 1, 'recover': 1})

    def test_archived_exact_request_reconciles_lost_queue_checkpoint_without_provider(self):
        complete = copy.deepcopy(self.produce())
        manifest = self.site / 'data/creations.json'
        archived_bytes = manifest.read_bytes()
        self.document = copy.deepcopy(next(saved for saved in reversed(self.saved)
            if saved['items'][0].get('archive_claim') and not saved['items'][0].get('video_path')))
        def unexpected(*args):
            self.fail('An already archived request must not call any production stage again.')
        result = self.produce(planner=unexpected, motion_preparer=unexpected, video_renderer=unexpected,
                              editor=unexpected, archiver=unexpected)
        self.assertEqual(result['status'], 'pending_review')
        self.assertEqual(result['sha256'], complete['sha256'])
        self.assertEqual(result['generated_at'], complete['generated_at'])
        self.assertEqual(result['caption'], PLAN['caption'])
        self.assertEqual([tag['tag'] for tag in result['hashtags']], PLAN['hashtags'])
        self.assertEqual(manifest.read_bytes(), archived_bytes)
        self.assertEqual(self.calls, {'clay': 1, 'plan': 1, 'submit': 1, 'recover': 0})

    def test_same_bytes_from_another_binding_are_never_adopted(self):
        self.produce()
        checkpoint = copy.deepcopy(next(saved for saved in reversed(self.saved)
            if saved['items'][0].get('archive_claim') and not saved['items'][0].get('video_path')))
        manifest = self.site / 'data/creations.json'
        original = json.loads(manifest.read_text())
        film = original['items'][0]
        video = (self.site / film['video_path']).read_bytes()
        for field, value in [('sequence_slot', 'other-slot'), ('source_id', 'other-source'),
                             ('source_photo_sha256', ['0' * 64, '1' * 64]),
                             ('duo_request_id', 'another-request'), ('duo_binding_sha256', '0' * 64)]:
            with self.subTest(field=field):
                changed = copy.deepcopy(original)
                changed['items'][0][field] = value
                manifest.write_text(json.dumps(changed))
                before = manifest.read_bytes()
                self.document = copy.deepcopy(checkpoint)
                with self.assertRaises(PipelineError) as caught:
                    self.produce()
                self.assertEqual(caught.exception.code, 'duplicate_video')
                self.assertEqual(manifest.read_bytes(), before)
                self.assertEqual((self.site / film['video_path']).read_bytes(), video)
        self.assertEqual(self.calls['submit'], 1)
        self.assertEqual(self.calls['recover'], 5)

    def test_bare_archive_merge_interruption_completes_owned_metadata(self):
        def interrupted(*args):
            self.assertIn('archive_claim', self.saved[-1]['items'][0])
            self.archive(*args)
            raise RuntimeError('Queue and richer metadata not yet saved')
        with self.assertRaises(RuntimeError):
            self.produce(archiver=interrupted)
        claim = copy.deepcopy(self.document['items'][0]['archive_claim'])
        manifest = self.site / 'data/creations.json'
        bare = json.loads(manifest.read_text())['items'][0]
        self.assertNotIn('generation_method', bare)
        def unexpected(*args):
            self.fail('Owned manifest entry and files already exist; do not archive again.')
        result = self.produce(archiver=unexpected)
        film = json.loads(manifest.read_text())['items'][0]
        self.assertEqual(result['status'], 'pending_review')
        self.assertEqual(film['source_roles'], ['Matthew', 'Lumen'])
        self.assertEqual(film['duo_request_id'], result['id'])
        self.assertEqual(film['generated_at'], claim['generated_at'])
        self.assertEqual(film['workflow_url'], bare['workflow_url'])
        self.assertEqual(self.calls, {'clay': 1, 'plan': 1, 'submit': 1, 'recover': 1})

    def test_owned_orphan_media_is_restored_on_failure_then_recovered(self):
        def interrupted(site, videos, run, repository):
            raw = videos[0][0]
            sha = hashlib.sha256(raw).hexdigest()
            claim = self.saved[-1]['items'][0]['archive_claim']
            self.assertEqual(claim['sha256'], sha)
            path = site / 'generated' / ('video-' + sha[:24] + '.mp4')
            path.write_bytes(raw)
            path.with_suffix('.jpg').write_bytes(b'old poster')
            raise RuntimeError('Manifest not yet saved')
        with self.assertRaises(RuntimeError):
            self.produce(archiver=interrupted)
        claim = copy.deepcopy(self.document['items'][0]['archive_claim'])
        path = self.site / 'generated' / ('video-' + claim['sha256'][:24] + '.mp4')
        before = path.read_bytes(), path.with_suffix('.jpg').read_bytes()
        def failed_rebuild(site, videos, run, repository):
            self.assertFalse(path.exists())
            self.assertFalse(path.with_suffix('.jpg').exists())
            path.write_bytes(b'incomplete rebuild')
            raise RuntimeError('Rebuild interrupted')
        with self.assertRaises(RuntimeError):
            self.produce(archiver=failed_rebuild)
        self.assertEqual((path.read_bytes(), path.with_suffix('.jpg').read_bytes()), before)
        result = self.produce()
        self.assertEqual(result['status'], 'pending_review')
        self.assertEqual(result['sha256'], claim['sha256'])
        self.assertEqual(result['generated_at'], claim['generated_at'])
        self.assertEqual(self.calls, {'clay': 1, 'plan': 1, 'submit': 1, 'recover': 2})

    def test_unowned_bare_archive_or_orphan_file_remains_untouched(self):
        def interrupted(*args):
            self.archive(*args)
            raise RuntimeError('After bare archive')
        with self.assertRaises(RuntimeError):
            self.produce(archiver=interrupted)
        self.document['items'][0].pop('archive_claim')
        checkpoint = copy.deepcopy(self.document)
        manifest = self.site / 'data/creations.json'
        bare_bytes = manifest.read_bytes()
        film = json.loads(bare_bytes)['items'][0]
        path = self.site / film['video_path']
        raw = path.read_bytes()
        for manifest_bytes in (bare_bytes, b'{"schema_version":1,"items":[]}'):
            with self.subTest(indexed=manifest_bytes == bare_bytes):
                self.document = copy.deepcopy(checkpoint)
                manifest.write_bytes(manifest_bytes)
                with self.assertRaises(PipelineError) as caught:
                    self.produce()
                self.assertEqual(caught.exception.code, 'duplicate_video')
                self.assertEqual(manifest.read_bytes(), manifest_bytes)
                self.assertEqual(path.read_bytes(), raw)
                self.assertNotIn('archive_claim', self.document['items'][0])
        self.assertEqual(self.calls['submit'], 1)

    def test_missing_two_person_evidence_or_wrong_cast_stops_before_extraction(self):
        good = copy.deepcopy(self.source)
        for change in [{'participant_count': 3}, {'participant_count': None}, {'related_videos': []},
                       {'original_watched': False}, {'kind': 'pov'}]:
            self.source = dict(good, **change)
            self.document = {'items': []}
            with self.subTest(change=change), self.assertRaises(PipelineError):
                self.produce()
        self.source = good
        self.cast.reverse()
        self.document = {'items': []}
        with self.assertRaises(PipelineError):
            self.produce()
        self.assertEqual(self.calls, {'clay': 0, 'plan': 0, 'submit': 0, 'recover': 0})

    def test_unpublished_clay_or_bad_photo_never_reaches_paid_boundary(self):
        self.save = lambda document: ''
        with self.assertRaises(PipelineError) as caught:
            self.produce()
        self.assertEqual(caught.exception.code, 'clay_not_published')
        self.assertEqual(self.calls['plan'], 0)
        self.document = {'items': []}
        (self.site / 'characters/Matthew.png').write_bytes(b'tampered')
        with self.assertRaises(PipelineError):
            self.produce()
        self.assertEqual(self.calls['submit'], 0)

    def test_lost_planner_reply_is_not_repeated(self):
        def lost(*args):
            self.calls['plan'] += 1
            raise TimeoutError('Lost reply')
        with self.assertRaises(TimeoutError):
            self.produce(planner=lost)
        with self.assertRaises(PipelineError) as caught:
            self.produce()
        self.assertEqual(caught.exception.code, 'submission_uncertain')
        self.assertEqual(self.calls, {'clay': 1, 'plan': 1, 'submit': 0, 'recover': 0})

    def test_edit_failure_recovers_same_remote_plan_and_clay_with_stale_source_evidence(self):
        def fail(*args):
            raise RuntimeError('Edit unavailable')
        with self.assertRaises(RuntimeError):
            self.produce(editor=fail)
        self.source['related_videos'] = []  # Existing remote recovery is not a new trend choice.
        result = self.produce()
        self.assertEqual(result['status'], 'pending_review')
        self.assertEqual(result['peer_count'], 2)
        self.assertEqual(self.calls, {'clay': 1, 'plan': 1, 'submit': 1, 'recover': 1})
        self.assertEqual(self.wardrobe.call_count, 1)
        self.assertEqual(self.order, ['window', 'wardrobe', 'clay', 'video', 'recover'])

    def test_saved_clay_hash_mismatch_and_changed_reference_block_remote_recovery(self):
        def fail(*args):
            raise RuntimeError('Edit unavailable')
        with self.assertRaises(RuntimeError):
            self.produce(editor=fail)
        row = self.document['items'][0]
        path = self.site / row['clay_path']
        path.write_bytes(MP4 + b'changed')
        with self.assertRaises(PipelineError) as caught:
            self.produce()
        self.assertEqual(caught.exception.code, 'media_integrity_failed')
        self.assertEqual(self.calls['recover'], 0)

    def test_video_submission_is_once_and_binds_two_images_then_clay(self):
        row = {'id': 'duo-test', 'model': 'bytedance/seedance-2.5',
               'clay_reference_url': 'https://example.com/verified-clay.mp4'}
        document = {'items': [row]}
        self.prepare_wardrobe(document, row, self.source, self.cast, self.root, self.save)
        requests = []
        class Transport:
            paid_posts = 0
        class Service:
            def __init__(self, directory, **kwargs): self.directory = directory
            def submit(inner, body):
                self.assertTrue(self.saved[-1]['items'][0]['submission_reserved'])
                requests.append(body)
                return {'id': 'local', 'remote_id': 'remote-existing', 'status': 'completed'}
            def recover(inner, remote, model):
                requests.append(('recover', remote, model))
                return {'id': 'local', 'status': 'completed'}
            def download(inner, ident):
                (inner.directory / 'generated').mkdir(parents=True, exist_ok=True)
                (inner.directory / 'generated' / (ident + '.mp4')).write_bytes(MP4)
        for _ in range(2):
            duo.render_video(document, row, self.cast, self.root, self.save,
                             service_factory=Service, transport_factory=Transport)
        body = requests[0]
        self.assertEqual([r['type'] for r in body['references']], ['image_url', 'image_url', 'video_url'])
        self.assertEqual([r['url'] for r in body['references'][:2]],
                         [ref['pinned_image_url'] for ref in row['wardrobe_references']])
        self.assertNotEqual(body['references'][0]['url'], self.cast[0]['image_url'])
        self.assertIn('left_start', body['prompt'])
        self.assertIn('right_start', body['prompt'])
        self.assertEqual((body['duration'], body['resolution'], body['aspect_ratio'], body['generate_audio']),
                         (6, '720p', '9:16', False))
        self.assertEqual(requests[1], ('recover', 'remote-existing', 'bytedance/seedance-2.5'))

    def test_ambiguous_video_reply_blocks_second_service_creation(self):
        row = {'id': 'duo-test', 'model': 'bytedance/seedance-2.5', 'clay_reference_url': 'https://example.com/clay.mp4'}
        self.prepare_wardrobe({'items': [row]}, row, self.source, self.cast, self.root, self.save)
        created = []
        class Transport:
            paid_posts = 1
        class LostService:
            def __init__(self, *args, **kwargs): created.append(True)
            def submit(self, body): raise TimeoutError('Lost response')
        for _ in range(2):
            with self.assertRaises(PipelineError) as caught:
                duo.render_video({'items': [row]}, row, self.cast, self.root, self.save,
                                 service_factory=LostService, transport_factory=Transport)
            self.assertEqual(caught.exception.code, 'submission_uncertain')
        self.assertEqual(created, [True])


if __name__ == '__main__':
    unittest.main()

import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from scripts import source_generation_queue as queue
from scripts.extract_motion_pose import ExtractionError
from scripts.generation_policy import DEFAULT
from scripts.pipeline_state import PipelineError


def source(number, people=1):
    ident = str(7700000000000000000 + number)
    return {'id': 'tiktok-' + ident, 'url': 'https://www.tiktok.com/@source/video/' + ident,
        'title': 'Observed dance ' + ident, 'source_kind': 'chatgpt_work', 'original_watched': True,
        'participant_count': people, 'material_group': 'male', 'kind': 'hands', 'transformation': 'none',
        'checks': {'solo': people == 1, 'fixed_camera': True, 'repetitive': True},
        'motion_summary': 'Visible performers repeat distinct arm gestures.',
        'recreation_notes': 'Fixed camera, visible hands and repeatable short motion.',
        'first_seen_at': '2026-12-02T08:00:00Z', 'last_seen_at': '2026-12-02T08:00:00Z',
        'metrics': {'views': None, 'likes': None}, 'related_videos': [
            {'url': 'https://www.tiktok.com/@peer%d/video/%d' % (i, 7800000000000000000 + i),
             'original_watched': True, 'same_pattern': True, 'note': 'Same observed gesture sequence.'} for i in (1, 2)]}


class SourceGenerationQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.site = Path(self.temp.name)
        (self.site / 'data').mkdir()
        (self.site / 'characters').mkdir()
        (self.site / 'data/creations.json').write_text('{"items":[]}')
        (self.site / 'data/generation-policy.json').write_text(json.dumps(dict(DEFAULT, duo_generation_status='enabled')))
        self.catalog = []
        for name in ('Matthew', 'Lumen'):
            raw = (name + ' original reference').encode()
            (self.site / 'characters' / (name + '.png')).write_bytes(raw)
            self.catalog.append({'id': name.lower(), 'name': name, 'character_group': name,
                'sha256': hashlib.sha256(raw).hexdigest(), 'image_url': 'https://raw.githubusercontent.com/yjr927/idore_tools/'
                    + 'a'*40 + '/site/characters/' + name + '.png', 'cast_type': 'solo', 'material_group': 'male',
                'asset_kind': 'single_character', 'enabled': True, 'auto_match_eligible': True,
                'canonical_for_role': True, 'auto_match_blockers': []})
        self.document, self.discovery = {'items': []}, {'videos': []}
        self.saved, self.calls = [], []

    def save(self, document):
        self.saved.append(copy.deepcopy(document))
        return 'b' * 40

    def archive(self, document, ident, request, slot, method, save):
        row = next((r for r in document['items'] if r['id'] == request), None)
        if row is None:
            row = {'id': request, 'source_id': ident, 'generation_method': method, 'sequence_slot': slot}
            document['items'].append(row)
        self.calls.append((ident, request, slot, 'recover' if row.get('remote_id') else 'submit'))
        sha = hashlib.sha256(ident.encode()).hexdigest()
        row.update(status='pending_review', video_path='generated/video-' + sha[:24] + '.mp4',
                   sha256=sha, generated_at='2026-12-02T08:01:00Z')
        path = self.site / 'data/creations.json'
        manifest = json.loads(path.read_text())
        manifest['items'].append(dict(row, kind='character'))
        path.write_text(json.dumps(manifest))
        save(document)
        return row

    def solo(self, document, catalog, discovery, site, run, slot, save, *, target_source_id, request_id):
        self.assertEqual(len(self.saved[-1]['source_queue']), len(document['source_queue']))
        self.assertEqual(request_id, next(j for j in document['source_queue'] if j['source_id'] == target_source_id)['production_item_id'])
        return self.archive(document, target_source_id, request_id, slot, 'agent_motion', save)

    def duo(self, document, source, cast, site, run, save, slot):
        self.assertEqual([c['character_group'] for c in cast], ['Matthew', 'Lumen'])
        return self.archive(document, source['id'], 'duo-' + slot + '-' + source['id'][7:], slot, 'duo_motion', save)

    def run_queue(self, **options):
        args = {'solo_producer': self.solo, 'duo_producer': self.duo}
        args.update(options)
        return queue.run_source_queue(self.document, self.catalog, self.discovery, self.site, '7', self.save, **args)

    def test_every_accepted_original_is_enqueued_before_work_without_three_slot_or_time_limit(self):
        self.discovery['videos'] = [source(n, 2 if n % 2 else 1) for n in range(1, 6)]
        self.assertTrue(queue.has_source_work(self.document, self.catalog, self.discovery, self.site))
        self.assertNotIn('source_queue', self.document)  # Preflight is pure.
        self.assertEqual(self.run_queue(), 5)
        self.assertEqual(len(self.saved[0]['source_queue']), 5)
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(len({r[0] for r in self.calls}), 5)
        self.assertTrue(all(r[2] == 'source-' + r[0][7:] for r in self.calls))
        self.assertEqual([j['status'] for j in self.document['source_queue']], ['pending_review'] * 5)
        self.assertEqual(self.run_queue(), 0)
        self.assertFalse(queue.has_source_work(self.document, self.catalog, self.discovery, self.site))
        self.assertEqual(len(self.calls), 5)

    def test_reobservation_does_not_create_another_job_and_new_source_adds_only_one(self):
        self.discovery['videos'] = [source(1)]
        self.assertEqual(self.run_queue(), 1)
        created = self.document['source_queue'][0]['created_at']
        self.discovery['videos'][0].update(last_seen_at='2026-12-03T21:00:00Z', metrics={'views': 123, 'likes': 4})
        self.discovery['videos'].append(source(2))
        self.assertEqual(self.run_queue(), 1)
        self.assertEqual(len(self.document['source_queue']), 2)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.document['source_queue'][0]['created_at'], created)

    def test_existing_finished_source_and_legacy_bound_failure_are_not_charged_again(self):
        done, failed, fresh = source(1), source(2, 2), source(3)
        self.discovery['videos'] = [done, failed, fresh]
        self.archive(self.document, done['id'], 'legacy-done', 'old-slot', 'agent_motion', lambda _: None)
        rejected = {'id': 'duo-2026-12-02-morning', 'source_id': failed['id'], 'generation_method': 'duo_motion',
            'sequence_slot': '2026-12-02-morning', 'status': 'needs_attention', 'stage': 'motion',
            'motion_revision': 'duo-observed-windows-v2', 'error_code': 'duo_no_clear_window'}
        self.document['items'].append(rejected)
        before = copy.deepcopy(rejected)
        self.calls = []
        self.assertEqual(self.run_queue(), 1)
        self.assertEqual([r[0] for r in self.calls], [fresh['id']])
        self.assertEqual(rejected, before)
        job = next(j for j in self.document['source_queue'] if j['source_id'] == failed['id'])
        self.assertEqual(job['production_item_id'], rejected['id'])
        self.assertEqual(job['status'], 'needs_attention')

    def test_unbound_legacy_no_fit_does_not_block_a_new_source(self):
        rejected = {'id': 'agent-2026-12-02-morning', 'generation_method': 'agent_motion',
            'sequence_slot': '2026-12-02-morning', 'status': 'needs_attention', 'error_code': 'no_fit',
            'plan_reserved_at': 'already charged'}
        self.document['items'].append(rejected)
        before = copy.deepcopy(rejected)
        self.discovery['videos'] = [source(1)]
        self.assertEqual(self.run_queue(), 1)
        self.assertEqual(rejected, before)
        self.assertEqual(len(self.document['source_queue']), 1)

    def test_existing_remote_resumes_original_binding_even_when_source_or_catalog_changed(self):
        original = source(1)
        row = {'id': 'agent-legacy', 'source_id': original['id'], 'source_url': original['url'],
            'source_snapshot': original, 'sequence_slot': '2026-11-30-evening', 'generation_method': 'agent_motion',
            'status': 'needs_attention', 'error_code': 'motion_render_failed', 'character': 'Kai', 'remote_id': 'paid-remote'}
        self.document['items'].append(row)
        self.discovery = {'videos': []}
        self.catalog = []
        self.assertEqual(self.run_queue(), 1)
        self.assertEqual(self.calls, [(original['id'], 'agent-legacy', '2026-11-30-evening', 'recover')])
        self.assertEqual(row['remote_id'], 'paid-remote')

    def test_saved_plan_keeps_its_source_snapshot_after_discovery_pagination(self):
        original = source(1)
        row = {'id': 'agent-legacy', 'source_id': original['id'], 'source_url': original['url'],
            'source_snapshot': original, 'sequence_slot': '2026-12-01-afternoon', 'generation_method': 'agent_motion',
            'status': 'plan_ready', 'plan_reserved_at': 'already planned', 'agent_plan': {'source_id': original['id']}}
        self.document['items'].append(row)
        def resume(document, catalog, discovery, site, run, slot, save, *, target_source_id, request_id):
            self.assertEqual(discovery['videos'], [original])
            self.assertEqual(request_id, row['id'])
            return self.solo(document, catalog, discovery, site, run, slot, save,
                             target_source_id=target_source_id, request_id=request_id)
        self.assertEqual(self.run_queue(solo_producer=resume), 1)
        self.assertEqual(row['plan_reserved_at'], 'already planned')

    def test_paid_request_without_result_remains_blocked_while_other_source_proceeds(self):
        first, second = source(1), source(2)
        self.discovery['videos'] = [first, second]
        reserved = {'id': 'agent-existing', 'source_id': first['id'], 'generation_method': 'agent_motion',
            'sequence_slot': 'old-slot', 'status': 'agent_planning', 'plan_reserved_at': 'reserved'}
        self.document['items'].append(reserved)
        self.assertEqual(self.run_queue(), 1)
        self.assertEqual([r[0] for r in self.calls], [second['id']])
        self.assertEqual(self.document['source_queue'][0]['status'], 'needs_attention')
        self.assertNotIn('remote_id', reserved)

    def test_wardrobe_paid_then_clay_failed_never_restarts_for_reobservation(self):
        first, second = source(1, 2), source(2)
        self.discovery['videos'] = [first, second]
        failed = {'id': 'duo-original', 'source_id': first['id'], 'source_snapshot': copy.deepcopy(first),
            'generation_method': 'duo_motion', 'sequence_slot': 'old-slot', 'status': 'needs_attention',
            'stage': 'motion', 'error_code': 'body_tracking_insufficient', 'motion_revision': 'older-revision',
            'wardrobe_reserved_at': 'already-paid', 'wardrobe_state': {'analysis': {'status': 'completed', 'reserved_at': 'paid'},
                'images': {'matthew': {'status': 'completed', 'reserved_at': 'paid'},
                           'lumen': {'status': 'completed', 'reserved_at': 'paid'}}}}
        self.document['items'].append(failed)
        before = copy.deepcopy(failed)
        self.assertTrue(queue.paid_binding(failed))
        self.assertEqual(self.run_queue(), 1)
        first['last_seen_at'] = '2026-12-03T22:00:00Z'
        self.assertEqual(self.run_queue(), 0)
        self.assertEqual([r[0] for r in self.calls], [second['id']])
        self.assertEqual(failed, before)

    def test_completed_wardrobe_can_continue_with_original_snapshot_and_nested_paid_ledger(self):
        original = source(1)
        row = {'id': 'agent-wardrobe', 'source_id': original['id'], 'source_snapshot': copy.deepcopy(original),
            'generation_method': 'agent_motion', 'sequence_slot': 'old-slot', 'status': 'wardrobe_ready',
            'wardrobe_state': {'analysis': {'reserved_at': 'paid', 'status': 'completed'},
                               'images': {'matthew': {'reserved_at': 'paid', 'status': 'completed'}}},
            'wardrobe_references': [{'character_id': 'matthew', 'sha256': 'c' * 64}]}
        self.document['items'].append(row)
        self.assertTrue(queue.wardrobe_paid(row))
        # An updated observation cannot replace the source already used for
        # clothing analysis; a missing current source must also remain resumable.
        self.discovery['videos'] = [dict(original, title='Later rewritten observation', material_group='female')]
        def resume(document, catalog, discovery, site, run, slot, save, *, target_source_id, request_id):
            self.assertEqual(discovery['videos'], [original])
            self.assertEqual(row['wardrobe_state']['analysis']['reserved_at'], 'paid')
            self.assertEqual(len(row['wardrobe_references']), 1)
            return self.solo(document, catalog, discovery, site, run, slot, save,
                             target_source_id=target_source_id, request_id=request_id)
        self.assertEqual(self.run_queue(solo_producer=resume), 1)
        self.assertEqual(self.calls[0][1], 'agent-wardrobe')

    def test_saved_uncertain_wardrobe_is_isolated_without_repeating_it(self):
        self.discovery['videos'] = [source(1), source(2)]
        attempts = []
        def producer(document, catalog, discovery, site, run, slot, save, *, target_source_id, request_id):
            attempts.append(target_source_id)
            if target_source_id == source(1)['id']:
                document['items'].append({'id': request_id, 'source_id': target_source_id, 'generation_method': 'agent_motion',
                    'sequence_slot': slot, 'status': 'needs_attention', 'stage': 'wardrobe',
                    'wardrobe_reserved_at': 'paid', 'error_code': 'wardrobe_submission_uncertain'})
                save(document)
                raise PipelineError('wardrobe_submission_uncertain', 'Wardrobe reply was lost')
            return self.solo(document, catalog, discovery, site, run, slot, save,
                             target_source_id=target_source_id, request_id=request_id)
        self.assertEqual(self.run_queue(solo_producer=producer), 1)
        self.assertEqual(self.run_queue(solo_producer=producer), 0)
        self.assertEqual(attempts, [source(1)['id'], source(2)['id']])

    def test_wardrobe_wrapped_save_failure_still_stops_the_whole_batch(self):
        self.discovery['videos'] = [source(1), source(2)]
        attempts, failed_once = [], []
        def save(document):
            if document['items'] and not failed_once:
                failed_once.append(True)
                raise RuntimeError('GitHub push failed')
            return self.save(document)
        def producer(document, catalog, discovery, site, run, slot, checkpoint, *, target_source_id, request_id):
            attempts.append(target_source_id)
            row = {'id': request_id, 'source_id': target_source_id, 'generation_method': 'agent_motion',
                'sequence_slot': slot, 'status': 'analyzing_wardrobe', 'stage': 'wardrobe', 'wardrobe_reserved_at': 'reserved'}
            document['items'].append(row)
            try:
                checkpoint(document)
            except RuntimeError:
                row.update(status='needs_attention', error_code='wardrobe_submission_uncertain')
                checkpoint(document)
                raise PipelineError('wardrobe_submission_uncertain', 'The inner module classified a lost step')
        with self.assertRaises(PipelineError):
            queue.run_source_queue(self.document, self.catalog, self.discovery, self.site, '7', save, solo_producer=producer)
        self.assertEqual(attempts, [source(1)['id']])

    def test_known_saved_failure_does_not_block_next_original(self):
        self.discovery['videos'] = [source(1), source(2)]
        def producer(document, catalog, discovery, site, run, slot, save, *, target_source_id, request_id):
            if target_source_id == source(1)['id']:
                document['items'].append({'id': request_id, 'source_id': target_source_id, 'generation_method': 'agent_motion',
                    'sequence_slot': slot, 'status': 'needs_attention', 'stage': 'motion', 'error_code': 'body_tracking_insufficient'})
                save(document)
                raise ExtractionError('body_tracking_insufficient')
            return self.solo(document, catalog, discovery, site, run, slot, save,
                             target_source_id=target_source_id, request_id=request_id)
        self.assertEqual(self.run_queue(solo_producer=producer), 1)
        self.assertEqual([r[0] for r in self.calls], [source(2)['id']])
        self.assertEqual(self.document['source_queue'][0]['status'], 'needs_attention')

    def test_unknown_or_unsaved_failure_stops_before_next_source(self):
        for mode in ('unknown', 'unsaved', 'save_failure'):
            with self.subTest(mode=mode):
                self.document, self.saved = {'items': []}, []
                self.discovery['videos'] = [source(1), source(2)]
                calls = []
                def producer(document, catalog, discovery, site, run, slot, save, *, target_source_id, request_id):
                    calls.append(target_source_id)
                    code = 'submission_uncertain' if mode == 'uncertain' else 'body_tracking_insufficient'
                    document['items'].append({'id': request_id, 'source_id': target_source_id, 'generation_method': 'agent_motion',
                        'sequence_slot': slot, 'status': 'needs_attention', 'stage': 'motion', 'error_code': code})
                    if mode not in ('unsaved', 'save_failure'):
                        save(document)
                    if mode == 'save_failure':
                        raise PipelineError('cloud_step_failed', 'Could not save')
                    if mode == 'unknown':
                        raise RuntimeError('Unexpected runtime failure')
                    if mode == 'uncertain':
                        raise PipelineError(code, 'Unknown provider response')
                    raise ExtractionError(code)
                with self.assertRaises((RuntimeError, PipelineError, ExtractionError)):
                    self.run_queue(solo_producer=producer)
                self.assertEqual(calls, [source(1)['id']])

    def test_saved_uncertain_submission_blocks_only_its_source_without_resubmitting(self):
        self.discovery['videos'] = [source(1), source(2)]
        attempted = []
        def producer(document, catalog, discovery, site, run, slot, save, *, target_source_id, request_id):
            attempted.append(target_source_id)
            if target_source_id == source(1)['id']:
                document['items'].append({'id': request_id, 'source_id': target_source_id, 'generation_method': 'agent_motion',
                    'sequence_slot': slot, 'status': 'needs_attention', 'stage': 'video',
                    'submission_reserved': True, 'error_code': 'submission_uncertain'})
                save(document)
                raise PipelineError('submission_uncertain', 'Response was lost; do not submit again')
            return self.solo(document, catalog, discovery, site, run, slot, save,
                             target_source_id=target_source_id, request_id=request_id)
        self.assertEqual(self.run_queue(solo_producer=producer), 1)
        self.assertEqual(self.run_queue(solo_producer=producer), 0)
        self.assertEqual(attempted, [source(1)['id'], source(2)['id']])
        self.assertEqual(self.document['source_queue'][0]['error_code'], 'submission_uncertain')

    def test_unconfirmed_queue_checkpoint_never_reaches_a_producer(self):
        self.discovery['videos'] = [source(1)]
        producer = Mock()
        with self.assertRaises(PipelineError):
            queue.run_source_queue(self.document, self.catalog, self.discovery, self.site, '7', lambda _: '',
                                   solo_producer=producer, duo_producer=producer)
        producer.assert_not_called()

    def test_duplicate_bindings_and_out_of_scope_originals_never_submit(self):
        candidate = source(1)
        self.discovery['videos'] = [candidate, dict(source(2), material_group='female'), source(3, 3)]
        self.document['items'] = [{'id': 'legacy-' + str(i), 'source_id': candidate['id'],
            'generation_method': 'agent_motion', 'status': 'agent_planning', 'plan_reserved_at': 'reserved'} for i in (1, 2)]
        producer = Mock()
        self.assertEqual(self.run_queue(solo_producer=producer), 0)
        producer.assert_not_called()
        self.assertEqual(len(self.document['source_queue']), 1)
        self.assertEqual(self.document['source_queue'][0]['error_code'], 'source_binding_conflict')


if __name__ == '__main__':
    unittest.main()

"""Orchestration boundaries: durable claims, exact review, and no paid retries."""
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import run_pipeline as runner
from scripts.pipeline_state import PipelineError, approve, approved_content, touch


class PipelineRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.site = Path(self.tmp.name) / 'site'
        self.state = self.site / 'data/pipeline.json'
        self.state.parent.mkdir(parents=True)
        self.addCleanup(patch.stopall)
        patch.object(runner, 'SITE', self.site).start()
        patch.object(runner, 'STATE', self.state).start()
        patch.object(runner, 'ROOT', Path(self.tmp.name)).start()
        patch.dict(os.environ, {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': runner.REPOSITORY,
            'GITHUB_RUN_ID': '12345678', 'GITHUB_ACTOR': 'reviewer',
            'OPENROUTER_API_KEY': 'not-a-real-cloud-key'}, clear=True).start()
        for name in ('creations', 'characters'):
            (self.site / ('data/' + name + '.json')).write_text('{"items":[]}')
        (self.site / 'data/discovery.json').write_text('{"runs":[],"videos":[]}')
        self.character = {'id': 'kai', 'name': 'KAI', 'character_group':'Matthew', 'material_group': 'male',
                          'cast_type': 'solo', 'enabled': True,
                          'image_url': 'https://example.com/kai.png'}
        self.wardrobe = patch('scripts.wardrobe_generation.prepare_wardrobe', side_effect=self.prepare_wardrobe).start()
        self.wardrobe_validation = patch('scripts.wardrobe_generation.validate_wardrobe_references',
            side_effect=lambda item, cast, **kwargs: item['wardrobe_references']).start()

    def prepare_wardrobe(self, document, item, source, cast, scratch, save, **kwargs):
        item.setdefault('wardrobe_binding', {'source_id': source['id'], 'character_ids': [c['id'] for c in cast]})
        item.setdefault('wardrobe_binding_sha256', 'c' * 64)
        item.setdefault('wardrobe_references', [{'character_id': c['id'], 'original_sha256': c.get('sha256'),
            'pinned_image_url': 'https://raw.githubusercontent.com/yjr927/idore_tools/' + 'c' * 40
                + '/site/generated/wardrobe-test.png', 'sha256': 'd' * 64} for c in cast])
        return item['wardrobe_references']

    def item(self):
        item = {'id': 'task-1234567890123456789', 'source_id': 'tiktok-1234567890123456789',
            'source_url': 'https://www.tiktok.com/@test/video/1234567890123456789',
            'title': 'Gesture dance', 'character': 'KAI', 'character_id': 'kai',
            'material_group': 'male', 'cast_type': 'solo', 'original_watched': True,
            'kind': 'hands', 'transformation': 'none', 'status': 'queued',
            'clay_reference_url': 'https://example.com/clay.mp4'}
        touch(item)
        return item

    def test_read_only_connection_check_does_not_erase_known_quota_failure(self):
        document = {'connections': {'openai': {'configured': True, 'status': 'insufficient_quota'}}}
        report = {'providers': {'openai': {'status': 'passed'}, 'openrouter': {'status': 'passed'}}}
        with patch('scripts.check_api_connections.check_connections', return_value=report):
            runner.connections(document)
        self.assertEqual(document['connections']['openai']['status'], 'insufficient_quota')
        self.assertEqual(document['connections']['openrouter']['status'], 'connected')

    def test_seed_completed_never_reintroduces_hidden_or_superseded_review_versions(self):
        current = self.approved()
        current['previous_versions'] = [{'sha256': 'b' * 64, 'video_path': 'generated/old-captioned.mp4'}]
        document = self.document(current)
        original_current = copy.deepcopy(current)
        def film(letter, **flags):
            return {'id': 'video-' + letter * 24, 'sha256': letter * 64, 'kind': 'character',
                    'generation_method': 'character_remake', 'character': 'Matthew',
                    'video_path': 'generated/video-' + letter * 24 + '.mp4', **flags}
        catalog = {'items': [film('a'), film('b', hidden=True),
            film('c', superseded_by='video-' + 'a' * 24),
            film('d', hidden=True, superseded_by='video-' + 'a' * 24), film('e')]}
        manifest = self.site / 'data/creations.json'
        manifest.write_text(json.dumps(catalog))
        before = manifest.read_bytes()
        runner.seed_completed(document)
        self.assertEqual([r['sha256'] for r in document['items']], ['a' * 64, 'e' * 64])
        self.assertEqual(document['items'][0], original_current)
        self.assertTrue(approved_content(document['items'][0]))
        self.assertEqual(document['items'][1]['status'], 'generating_copy')
        seeded = copy.deepcopy(document)
        runner.seed_completed(document)
        self.assertEqual(document, seeded)
        self.assertEqual(manifest.read_bytes(), before)

    def test_router_copy_success_and_errors_do_not_clear_direct_openai_history(self):
        item = self.approved()
        document = self.document(item)
        document['connections']['openai'] = {'configured': True, 'status': 'insufficient_quota'}
        with patch('scripts.pipeline_copy.generate_copy', return_value={'caption': 'KAI in motion.', 'hashtags': [{'tag': '#KAI'}]}):
            runner.copy_for(document, item)
        self.assertEqual(document['connections']['copy']['provider'], 'openrouter')
        self.assertEqual(document['connections']['copy']['status'], 'connected')
        self.assertEqual(document['connections']['openai']['status'], 'insufficient_quota')
        item['stage'] = 'copy'
        runner.record_failure(document, item, PipelineError('insufficient_quota', 'OpenRouter quota test'))
        self.assertEqual(document['connections']['copy']['status'], 'insufficient_quota')
        self.assertEqual(document['connections']['openai']['status'], 'insufficient_quota')

    @staticmethod
    def document(item):
        return {'schema_version': 1, 'items': [item], 'connections': {}, 'requests': []}

    def approved(self):
        item = self.item()
        item.update(status='pending_review', video_path='generated/video-' + 'a' * 24 + '.mp4',
                    sha256='a' * 64, caption='Watch KAI catch the rhythm.',
                    hashtags=[{'tag': '#KAI', 'category': 'brand', 'reason': 'Character',
                               'source_url': None, 'observed_at': None}])
        touch(item)
        approve(item, item['revision'], item['caption'], '#KAI #HandDance #Gesture', 'reviewer')
        self.assertTrue(approved_content(item))
        return item

    def test_video_claim_is_durable_before_submit_and_ambiguous_retry_is_blocked(self):
        item = self.item(); document = self.document(item)
        def submit(body):
            persisted = json.loads(self.state.read_text())['items'][0]
            self.assertTrue(persisted['submission_reserved'])
            self.assertEqual(persisted['status'], 'generating_video')
            self.assertEqual(body['mode'], 'references')
            self.assertEqual(len(body['references']), 2)
            self.assertEqual(body['references'][0]['url'], item['wardrobe_references'][0]['pinned_image_url'])
            self.assertNotEqual(body['references'][0]['url'], self.character['image_url'])
            raise TimeoutError('Do not serialize upstream data.')
        with patch('video_service.VideoService') as service, patch('scripts.run_clay_video_generation.ObservedTransport') as transport:
            transport.return_value.diagnosis = {}
            service.return_value.submit.side_effect = submit
            with self.assertRaises(PipelineError) as caught:
                runner.generate_video(document, item, self.character, Path(self.tmp.name))
            self.assertEqual(caught.exception.code, 'submission_uncertain')
            with self.assertRaises(PipelineError) as caught:
                runner.generate_video(document, item, self.character, Path(self.tmp.name))
            self.assertEqual(caught.exception.code, 'submission_uncertain')
            self.assertEqual(service.return_value.submit.call_count, 1)
            self.assertEqual(service.call_count, 1)
            self.assertEqual(self.wardrobe.call_count, 1)

    def test_new_solo_prepares_wardrobe_then_clay_then_video_and_old_remote_skips_both(self):
        item = self.item()
        item.pop('clay_reference_url')
        item.update(character_image=self.character['image_url'], transformation='outfit')
        character = dict(self.character, before_prompt='before', after_prompt='after')
        order = []
        def wardrobe(*args, **kwargs):
            order.append('wardrobe')
            return self.prepare_wardrobe(*args, **kwargs)
        def clay(document, row, scratch):
            self.assertIn('wardrobe_references', row)
            order.append('clay')
            row['clay_reference_url'] = 'https://example.com/measured-clay.mp4'
            return row['clay_reference_url']
        def submit(body):
            order.append('video')
            saved = json.loads(self.state.read_text())['items'][0]
            self.assertEqual(saved['wardrobe_references'], item['wardrobe_references'])
            self.assertEqual(body['references'][0]['url'], item['wardrobe_references'][0]['pinned_image_url'])
            self.assertEqual(body['references'][1]['url'], item['clay_reference_url'])
            self.assertEqual(len(body['references']), 2)
            self.assertIn('new clothing', body['prompt'])
            return {'id': 'local', 'remote_id': 'paid-once', 'status': 'completed'}
        self.wardrobe.side_effect = wardrobe
        with patch.object(runner, 'prepare_clay', side_effect=clay) as motion, \
                patch.object(runner, 'prepare_styles') as old_styles, patch('video_service.VideoService') as service:
            service.return_value.submit.side_effect = submit
            service.return_value.recover.return_value = {'id': 'local', 'status': 'completed'}
            runner.render_motion_file(self.document(item), item, character, Path(self.tmp.name))
            refs = copy.deepcopy(item['wardrobe_references'])
            runner.render_motion_file(self.document(item), item, character, Path(self.tmp.name))
            self.assertEqual(order, ['wardrobe', 'clay', 'video'])
            service.return_value.recover.assert_called_once_with('paid-once', item['model'])
            service.return_value.submit.assert_called_once()
            motion.assert_called_once()
            old_styles.assert_not_called()
            self.assertEqual(item['wardrobe_references'], refs)
            self.assertEqual(item['character_image'], self.character['image_url'])

    def test_missing_or_invalid_wardrobe_stops_before_motion_or_video_service(self):
        self.wardrobe_validation.side_effect = PipelineError('wardrobe_integrity_failed', 'Invalid saved outfit')
        with patch.object(runner, 'prepare_clay') as clay, patch('video_service.VideoService') as service:
            with self.assertRaises(PipelineError) as caught:
                runner.render_motion_file(self.document(self.item()), self.item(), self.character, Path(self.tmp.name))
        self.assertEqual(caught.exception.code, 'wardrobe_integrity_failed')
        clay.assert_not_called()
        service.assert_not_called()

    def test_saved_solo_wardrobe_is_reused_after_clay_preparation_interrupts(self):
        item = self.item()
        item.pop('clay_reference_url')
        document = self.document(item)
        with patch.object(runner, 'prepare_clay', side_effect=PipelineError('motion_interrupted', 'Stop before video')) as clay, \
                patch('video_service.VideoService') as service:
            for _ in range(2):
                with self.assertRaises(PipelineError) as caught:
                    runner.render_motion_file(document, item, self.character, Path(self.tmp.name))
                self.assertEqual(caught.exception.code, 'motion_interrupted')
            self.assertEqual(self.wardrobe.call_count, 1)
            self.assertEqual(clay.call_count, 2)
            self.assertNotIn('submission_reserved', item)
            service.assert_not_called()

    def test_motion_recovery_rejects_changed_source_before_window_search(self):
        item = self.item()
        item['wardrobe_state'] = {'analysis': {'source_sha256': 'a' * 64}}
        original = Path(self.tmp.name) / 'original.mp4'
        original.write_bytes(b'changed original bytes')
        with patch('scripts.solo_motion_windows.select_solo_window') as search, \
                patch.object(runner, 'shell') as shell, patch('video_service.VideoService') as service:
            with self.assertRaises(PipelineError) as caught:
                runner.prepare_clay(self.document(item), item, Path(self.tmp.name), original=original)
        self.assertEqual(caught.exception.code, 'source_mismatch')
        search.assert_not_called()
        shell.assert_not_called()
        service.assert_not_called()

    def test_motion_window_failure_keeps_diagnostics_and_saved_outfit(self):
        from scripts.extract_motion_pose import ExtractionError
        item = self.item()
        refs = [{'character_id': 'kai', 'sha256': 'b' * 64}]
        item.update(wardrobe_references=copy.deepcopy(refs), wardrobe_reserved_at='paid-once')
        original = Path(self.tmp.name) / 'original.mp4'
        original.write_bytes(b'original bytes')
        quality = {'windows': [{'start_seconds': 0, 'reason': 'body_tracking_insufficient',
            'quality': {'body': {'left_wrist': {'coverage': 0.4}}}}]}
        with patch('scripts.solo_motion_windows.select_solo_window',
                   side_effect=ExtractionError('solo_no_clear_window', quality)), \
                patch.object(runner, 'shell') as shell, patch('video_service.VideoService') as service:
            with self.assertRaises(PipelineError) as caught:
                runner.prepare_clay(self.document(item), item, Path(self.tmp.name), original=original)
        self.assertEqual(caught.exception.code, 'solo_no_clear_window')
        saved = json.loads(self.state.read_text())['items'][0]
        self.assertEqual(saved['motion_quality'], quality)
        self.assertEqual(saved['wardrobe_references'], refs)
        self.assertEqual(saved['wardrobe_reserved_at'], 'paid-once')
        self.assertNotIn('submission_reserved', saved)
        shell.assert_not_called()
        service.assert_not_called()

    def test_selected_motion_window_is_fixed_before_render_and_reused(self):
        item = self.item()
        item.pop('clay_reference_url')
        original = Path(self.tmp.name) / 'original.mp4'
        original.write_bytes(b'same original bytes')
        digest = hashlib.sha256(original.read_bytes()).hexdigest()
        item['wardrobe_state'] = {'analysis': {'source_sha256': digest}}
        selected = {'source_sha256': digest, 'start_seconds': 3, 'source_start_frame': 90, 'duration': 6}
        motion = {'quality': {'source_start_seconds': 3, 'source_start_frame': 90}, 'frames': []}
        def render(args, **kwargs):
            self.assertEqual(json.loads(self.state.read_text())['items'][0]['motion_source_window'], selected)
            if 'scripts/package_clay_preview.py' in args:
                packed = Path(self.tmp.name) / 'clay'
                packed.mkdir(exist_ok=True)
                (packed / 'clay-bizzyboom.mp4').write_bytes(b'measured clay')
        real_checkpoint = runner.checkpoint
        def save(document):
            real_checkpoint(document)
            return 'c' * 40
        with patch('scripts.solo_motion_windows.select_solo_window', return_value=motion) as search, \
                patch.object(runner, 'shell', side_effect=render), patch.object(runner, 'checkpoint', side_effect=save):
            document = self.document(item)
            runner.prepare_clay(document, item, Path(self.tmp.name), original=original)
            runner.prepare_clay(document, item, Path(self.tmp.name), original=original)
        self.assertEqual([call.kwargs['selected_start'] for call in search.call_args_list], [None, 3])
        self.assertEqual(item['motion_source_window'], selected)
        self.assertEqual(item['clay_quality']['source_start_frame'], 90)
        self.assertIn('/' + 'c' * 40 + '/site/generated/clay-', item['clay_reference_url'])

    def test_material_classification_gates_precede_video_service(self):
        cases = [({'material_group': 'female'}, {}), ({'cast_type': 'group'}, {}),
                 ({'original_watched': False}, {}), ({'transformation': 'unknown'}, {}),
                 ({'kind': 'pov'}, {}), ({}, {'enabled': False}),
                 ({'material_group': 'unknown'}, {'material_group': 'unknown'})]
        for item_change, character_change in cases:
            item = dict(self.item(), **item_change)
            character = dict(self.character, **character_change)
            with self.subTest(item=item_change, character=character_change):
                with patch('video_service.VideoService') as service:
                    service.return_value.submit.side_effect = TimeoutError('Paid boundary must not be reached.')
                    with self.assertRaises(PipelineError) as caught:
                        runner.generate_video(self.document(item), item, character, Path(self.tmp.name))
                    self.assertEqual(caught.exception.code, 'material_required')
                    service.assert_not_called()

    def test_checkpoint_failure_stops_both_paid_boundaries(self):
        item = self.item(); document = self.document(item)
        failure = PipelineError('checkpoint_failed', 'No durable checkpoint.')
        with patch.object(runner, 'checkpoint', side_effect=failure), patch('video_service.VideoService') as service:
            with self.assertRaises(PipelineError):
                runner.generate_video(document, item, self.character, Path(self.tmp.name))
            service.return_value.submit.assert_not_called()
        item = self.approved(); document = self.document(item)
        with patch.object(runner, 'checkpoint', side_effect=failure), patch('scripts.pipeline_copy.generate_copy') as copy_call:
            with self.assertRaises(PipelineError): runner.copy_for(document, item, allow_repeat=True)
            copy_call.assert_not_called()

    def test_copy_adapter_checkpoints_claim_and_revokes_approval_before_paid_call(self):
        item = self.approved(); document = self.document(item)
        previous_sha = item['sha256']
        result = {'caption': 'New caption.', 'captions': ['New caption.', 'Second.', 'Third.'],
                  'hashtags': [{'tag': '#KAI', 'reason': 'Character', 'category': 'brand',
                                'source_url': None, 'observed_at': None}],
                  'sources': [], 'trend_note': 'No verified recent trend.'}
        def generate(completed, **kwargs):
            persisted = json.loads(self.state.read_text())['items'][0]
            self.assertTrue(persisted['copy_reserved'])
            self.assertEqual(persisted['status'], 'generating_copy')
            self.assertEqual(persisted['approval']['status'], 'pending')
            self.assertFalse(approved_content(persisted))
            self.assertEqual(completed['id'], Path(item['video_path']).stem)
            self.assertEqual(completed['status'], 'completed')
            self.assertEqual(completed['sha256'], previous_sha)
            self.assertEqual(kwargs['site_dir'], self.site)
            return result
        with patch('scripts.pipeline_copy.generate_copy', side_effect=generate):
            runner.copy_for(document, item, allow_repeat=True)
        self.assertEqual(item['status'], 'pending_review')
        self.assertEqual(item['approval']['status'], 'pending')
        self.assertEqual(item['caption'], 'New caption.')
        self.assertFalse(approved_content(item))

    def test_copy_failure_preserves_claim_and_invalidates_old_approval(self):
        item = self.approved(); document = self.document(item)
        with patch('scripts.pipeline_copy.generate_copy', side_effect=TimeoutError('not public')) as generate:
            with self.assertRaises(TimeoutError): runner.copy_for(document, item, allow_repeat=True)
            self.assertTrue(item['copy_reserved'])
            self.assertFalse(approved_content(item))
            with self.assertRaises(PipelineError) as caught: runner.copy_for(document, item)
        self.assertEqual(caught.exception.code, 'copy_submission_uncertain')
        self.assertEqual(generate.call_count, 1)

    def test_unconfigured_tiktok_retains_approval_without_network(self):
        item = self.approved(); document = self.document(item)
        with patch('tiktok_draft_service.TikTokDraftService') as service:
            runner.send_draft(document, item)
            service.assert_not_called()
        self.assertEqual(item['status'], 'approved')
        self.assertEqual(item['tiktok']['status'], 'not_configured')
        self.assertTrue(approved_content(item))
        self.assertNotIn('upload_reserved', item)

    def test_changed_caption_cannot_upload_under_old_approval(self):
        item = self.approved(); item['caption'] = 'Changed after approval.'
        before = copy.deepcopy(item)
        with patch('tiktok_draft_service.TikTokDraftService') as service:
            with self.assertRaises(PipelineError) as caught:
                runner.send_draft(self.document(item), item)
            service.assert_not_called()
        self.assertEqual(caught.exception.code, 'approval_required')
        self.assertEqual(item, before)

    def run_action(self, item, action, **settings):
        self.state.write_text(json.dumps(self.document(item)))
        body = {'action': action, 'item_id': item['id'], 'request_id': 'review-request-123',
                'revision': item['revision']}
        body.update(settings)
        with patch.dict(os.environ, {'PIPELINE_INPUTS': json.dumps(body)}):
            code = runner.main()
        return code, json.loads(self.state.read_text())

    def test_stale_approval_invalid_caption_tags_and_request_do_not_mutate_item(self):
        item = self.approved()
        item.update(status='pending_review', approval={'status': 'pending'})
        touch(item)
        cases = [({'revision': 'stale'}, 'approve'),
                 ({'caption': '', 'hashtags': '#KAI'}, 'approve'),
                 ({'caption': 'A caption.', 'hashtags': 'bad-tag'}, 'approve'),
                 ({'request_id': '!'}, 'approve'), ({}, 'invalid-action')]
        with patch('scripts.pipeline_copy.generate_copy') as paid_copy, patch('tiktok_draft_service.TikTokDraftService') as upload:
            for settings, action in cases:
                with self.subTest(action=action, settings=settings):
                    code, persisted = self.run_action(copy.deepcopy(item), action, **settings)
                    self.assertEqual(code, 1)
                    self.assertEqual(persisted['items'][0], item)
            paid_copy.assert_not_called(); upload.assert_not_called()

    def test_retry_cannot_rewrite_already_uploaded_item(self):
        item = self.approved()
        item.update(status='draft_sent', upload_reserved=True)
        touch(item)
        before = copy.deepcopy(item)
        with patch('scripts.pipeline_copy.generate_copy') as copy_call:
            code, persisted = self.run_action(item, 'retry')
            self.assertEqual(code, 1)
            copy_call.assert_not_called()
        self.assertEqual(persisted['items'][0], before)

    def test_duplicate_request_cannot_start_another_paid_operation(self):
        item = self.item(); document = self.document(item)
        document['requests'] = ['duplicate-request-123']
        self.state.write_text(json.dumps(document))
        settings = {'action': 'sync', 'request_id': 'duplicate-request-123'}
        with patch.dict(os.environ, {'PIPELINE_INPUTS': json.dumps(settings)}):
            with patch.object(runner, 'generate_video') as video, patch('scripts.pipeline_copy.generate_copy') as copy_call:
                self.assertEqual(runner.main(), 0)
                video.assert_not_called(); copy_call.assert_not_called()
        self.assertEqual(json.loads(self.state.read_text())['items'][0], item)

    def test_legacy_scheduler_only_recovers_existing_nonagent_job(self):
        rows = [dict(self.item(), id='queued'),
                dict(self.item(), id='unconfirmed', submission_reserved=True, status='generating_video'),
                dict(self.item(), id='agent', agent_plan={'trend_id': 'test'}, remote_id='job-A', status='generating_video'),
                dict(self.item(), id='existing', remote_id='job-B', status='generating_video')]
        document = self.document(rows[0])
        document['items'] = rows
        self.state.write_text(json.dumps(document))
        (self.site / 'data/characters.json').write_text(json.dumps({'items': [self.character]}))
        with patch.object(runner, 'generate_video') as recover, patch.object(runner, 'copy_for') as paid_copy:
            self.assertEqual(runner.main(), 0)
        self.assertEqual([c.args[1]['id'] for c in recover.call_args_list], ['existing'])
        paid_copy.assert_not_called()

    def test_legacy_retry_cannot_generate_unplanned_video(self):
        with patch.object(runner, 'generate_video') as paid_render:
            code, _ = self.run_action(self.item(), 'retry')
        self.assertEqual(code, 1)
        paid_render.assert_not_called()

    def test_completed_agent_films_can_be_reviewed_but_not_rerendered_or_recopied(self):
        for method in ('character_remake', 'duo_motion', 'agent_motion'):
            with self.subTest(generation_method=method):
                original = self.approved()
                original.update(status='pending_review', generation_method=method,
                                agent_plan={'photo_ids':['matthew']}, approval={'status':'pending'})
                if method == 'duo_motion':
                    original.update(character='Matthew + Lumen', cast_type='group', participant_count=2,
                                    source_roles=['Matthew', 'Lumen'],
                                    agent_plan={'photo_ids':['matthew', 'lumen']})
                elif method == 'agent_motion':
                    original['agent_plan'].update(source_id=original['source_id'], source_url=original['source_url'])
                    original['motion_binding'] = [original['source_id'], original['source_url'], 'matthew', 'b' * 64]
                touch(original)
                with patch.object(runner,'send_draft') as send, patch.object(runner,'generate_video') as generate, \
                        patch.object(runner,'copy_for') as copy_call:
                    code, saved = self.run_action(copy.deepcopy(original),'approve',caption='Matthew caught the beat.',hashtags='#Matthew #CharacterEdit')
                    self.assertEqual(code,0)
                    self.assertEqual(saved['items'][0]['status'],'approved')
                    self.assertTrue(approved_content(saved['items'][0]))
                    self.assertEqual(saved['items'][0]['approval']['sha256'], original['sha256'])
                    send.assert_called_once()
                    code, saved = self.run_action(copy.deepcopy(original),'reject')
                    self.assertEqual(code,0)
                    self.assertEqual(saved['items'][0]['status'],'rejected')
                    for action in ('copy','retry'):
                        code, saved = self.run_action(copy.deepcopy(original),action)
                        self.assertEqual(code,1)
                        self.assertEqual(saved['last_error']['code'],'not_ready')
                    send.assert_called_once()
                    generate.assert_not_called()
                    copy_call.assert_not_called()

    def test_source_motion_review_rejects_unfinished_or_unbound_media_without_side_effects(self):
        original = self.approved()
        original.update(status='pending_review', generation_method='agent_motion', approval={'status':'pending'},
                        agent_plan={'source_id': original['source_id'], 'source_url': original['source_url']},
                        motion_binding=[original['source_id'], original['source_url'], 'matthew', 'b' * 64])
        invalid = [
            {'status': status} for status in ('planning', 'generating_video', 'rendering_sequence', 'generated', 'needs_attention')
        ] + [
            {'video_path': ''}, {'video_path': 'reference-assets/clay.mp4'},
            {'sha256': ''}, {'sha256': 'invalid'}, {'source_id': ''}, {'source_url': ''},
            {'source_url': 'https://www.tiktok.com/@test/video/9999999999999999999'},
            {'agent_plan': {}}, {'agent_plan': {'source_id': 'tiktok-9999999999999999999', 'source_url': original['source_url']}},
            {'motion_binding': []}, {'motion_binding': ['tiktok-9999999999999999999', original['source_url'], 'matthew', 'b' * 64]},
            {'trend_id': 'tiktok-9999999999999999999'}, {'upload_reserved': True},
        ]
        with patch.object(runner, 'send_draft') as send, patch.object(runner, 'generate_video') as generate, \
                patch.object(runner, 'copy_for') as copy_call:
            for change in invalid:
                for action in ('approve', 'reject'):
                    with self.subTest(change=change, action=action):
                        item = dict(copy.deepcopy(original), **change)
                        touch(item)
                        code, saved = self.run_action(item, action, caption='Matthew caught the beat.', hashtags='#Matthew #Dance')
                        self.assertEqual(code, 1)
                        self.assertEqual(saved['last_error']['code'], 'not_ready')
                        self.assertEqual(saved['items'][0], item)
            send.assert_not_called()
            generate.assert_not_called()
            copy_call.assert_not_called()

    def test_planned_motion_rechecks_real_evidence_and_returns_unarchived_clip(self):
        source_id = '1234567890123456789'
        source = {'id': 'tiktok-' + source_id, 'url': 'https://www.tiktok.com/@one/video/' + source_id,
                  'material_group': 'male', 'original_watched': True, 'source_kind': 'chatgpt_work',
                  'checks': {'solo': True, 'fixed_camera': True}, 'kind': 'hands', 'transformation': 'none', 'motion_summary': 'arm swing',
                  'recreation_notes': 'Follow the repeated arm swing in a fixed shot.',
                  'metrics': {'views': 1500000, 'likes': 120000}, 'metric_display': {'views': '1.5M', 'likes': '120K'},
                  'related_videos': [{'url': f'https://www.tiktok.com/@peer{p}/video/123456789012345670{p}',
                                      'original_watched': True, 'same_pattern': True, 'note': 'Repeated arm swing'}
                                     for p in (1, 2)]}
        item = {'id': 'agent-slot', 'agent_plan': {'trend_id': source['id'], 'photo_ids': ['kai']}}
        character = dict(self.character, sha256='a' * 64, auto_match_eligible=True)
        scratch = Path(self.tmp.name)
        with patch.object(runner, 'render_motion_file', return_value=scratch / 'unedited.mp4') as motion:
            for changes, image in [({'recreation_notes': ''}, character),
                                   ({}, dict(character, material_group='female')),
                                   ({}, dict(character, id='alternate'))]:
                with self.subTest(changes=changes, image=image['id']), self.assertRaises(PipelineError):
                    runner.render_agent_motion(self.document(item), item, dict(source, **changes), image, scratch)
            motion.assert_not_called()
            self.assertEqual(runner.render_agent_motion(self.document(item), item, source, character, scratch),
                             scratch / 'unedited.mp4')
            motion.assert_called_once()
            with self.assertRaisesRegex(PipelineError, '已绑定'):
                runner.render_agent_motion(self.document(item), item, source, dict(character, sha256='b' * 64), scratch)
        self.assertEqual(json.loads((self.site / 'data/creations.json').read_text())['items'], [])

    @staticmethod
    def account_env(account='openid-private-account-A', label='@kai_owner'):
        return {'TIKTOK_ACCESS_TOKEN': 'not-a-real-tiktok-access-token',
                'TIKTOK_ACCOUNT_ID': account, 'TIKTOK_ACCOUNT_LABEL': label}

    @staticmethod
    def fingerprint(account):
        return hashlib.sha256(('tiktok-account-v1:' + account).encode()).hexdigest()

    def test_tiktok_connection_requires_account_and_label_and_hides_openid(self):
        report = {'providers': {'openai': {'status': 'passed'}, 'openrouter': {'status': 'passed'}}}
        document = self.document(self.item())
        env = self.account_env()
        with patch('scripts.check_api_connections.check_connections', return_value=report):
            for missing in ('TIKTOK_ACCESS_TOKEN', 'TIKTOK_ACCOUNT_ID', 'TIKTOK_ACCOUNT_LABEL'):
                with self.subTest(missing=missing), patch.dict(os.environ, dict(env, **{missing: ''})):
                    runner.connections(document)
                    self.assertFalse(document['connections']['tiktok']['configured'])
                    self.assertEqual(document['connections']['tiktok']['account_fingerprint'], '')
            with patch.dict(os.environ, env):
                runner.connections(document)
        account = document['connections']['tiktok']
        self.assertTrue(account['configured'])
        self.assertEqual(account['account_label'], '@kai_owner')
        self.assertEqual(account['account_fingerprint'], self.fingerprint(env['TIKTOK_ACCOUNT_ID']))
        public = self.state.read_text()
        self.assertNotIn(env['TIKTOK_ACCOUNT_ID'], public)
        self.assertNotIn(env['TIKTOK_ACCESS_TOKEN'], public)

    def test_approval_without_connected_account_cannot_upload_after_activation(self):
        item = self.approved()
        item.update(status='pending_review', approval={'status': 'pending'})
        touch(item)
        code, document = self.run_action(item, 'approve', caption=item['caption'],
            hashtags='#KAI #Gesture', target_account='')
        self.assertEqual(code, 0)
        current = document['items'][0]
        self.assertEqual(current['status'], 'approved')
        self.assertIsNone(current['approval']['target_account'])
        with patch.dict(os.environ, self.account_env()), patch('tiktok_draft_service.TikTokDraftService') as service:
            runner.send_draft(document, current)
            service.assert_not_called()
        self.assertEqual(current['status'], 'pending_review')
        self.assertEqual(current['approval'], {'status': 'pending'})
        self.assertFalse(approved_content(current))
        self.assertNotIn('upload_reserved', current)

    def test_account_change_revokes_approval_without_upload(self):
        item = self.approved()
        item['approval']['target_account'] = self.fingerprint('openid-private-account-A')
        with patch.dict(os.environ, self.account_env('openid-private-account-B', '@new_owner')):
            with patch('tiktok_draft_service.TikTokDraftService') as service:
                runner.send_draft(self.document(item), item)
                service.assert_not_called()
        self.assertEqual(item['status'], 'pending_review')
        self.assertEqual(item['approval'], {'status': 'pending'})
        self.assertNotIn('upload_reserved', item)

    def test_old_page_account_fingerprint_cannot_mutate_approval(self):
        item = self.approved()
        item.update(status='pending_review', approval={'status': 'pending'})
        touch(item)
        before = copy.deepcopy(item)
        with patch.dict(os.environ, self.account_env('openid-private-account-B', '@new_owner')):
            with patch('tiktok_draft_service.TikTokDraftService') as service:
                code, document = self.run_action(item, 'approve', caption='Approved caption.',
                    hashtags='#KAI #Gesture', target_account=self.fingerprint('openid-private-account-A'))
                service.assert_not_called()
        self.assertEqual(code, 1)
        self.assertEqual(document['items'][0], before)

    def test_approval_binds_the_exact_reviewed_runtime_account(self):
        item = self.approved()
        item.update(status='pending_review', approval={'status': 'pending'})
        touch(item)
        env = self.account_env()
        target = self.fingerprint(env['TIKTOK_ACCOUNT_ID'])
        with patch.dict(os.environ, env), patch.object(runner, 'send_draft') as upload:
            code, document = self.run_action(item, 'approve', caption='Approved caption.',
                hashtags='#KAI #Gesture', target_account=target)
            upload.assert_called_once()
        current = document['items'][0]
        self.assertEqual(code, 0)
        self.assertEqual(current['approval']['target_account'], target)
        self.assertEqual(current['approval']['account_label'], '@kai_owner')
        self.assertTrue(approved_content(current))

    def test_private_receipt_and_public_claim_survive_upload_exception(self):
        item = self.approved(); document = self.document(item)
        env = self.account_env()
        item['approval']['target_account'] = self.fingerprint(env['TIKTOK_ACCOUNT_ID'])
        receipt = Path(self.tmp.name) / 'artifacts/tiktok-private/12345678/tiktok-draft-receipts.json'
        def fail_upload(*args, **kwargs):
            self.assertTrue(receipt.is_file())
            persisted = json.loads(self.state.read_text())['items'][0]
            self.assertTrue(persisted['upload_reserved'])
            self.assertEqual(persisted['status'], 'uploading')
            receipt.write_text(json.dumps({'schema_version': 1, 'uploads': {
                item['id']: {'publish_id': 'private-publish-id', 'phase': 'init_accepted'}}}))
            raise TimeoutError('Uncertain outcome; do not send again.')
        with patch.dict(os.environ, env), patch('tiktok_draft_service.TikTokDraftService') as service:
            service.return_value.send_draft.side_effect = fail_upload
            with self.assertRaises(TimeoutError): runner.send_draft(document, item)
            service.assert_called_once_with(receipt.parent)
            self.assertTrue(receipt.is_file())
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
            self.assertIn('private-publish-id', receipt.read_text())
            self.assertNotIn('private-publish-id', self.state.read_text())
            with self.assertRaises(PipelineError) as caught: runner.send_draft(document, item)
            self.assertEqual(caught.exception.code, 'upload_uncertain')
            self.assertEqual(service.return_value.send_draft.call_count, 1)


if __name__ == '__main__': unittest.main()

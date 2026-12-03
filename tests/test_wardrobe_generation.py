import base64
import copy
import hashlib
import json
from pathlib import Path
import struct
import tempfile
import unittest
import zlib

from scripts.pipeline_state import PipelineError
from scripts.run_photo_generation import PhotoError
from scripts.wardrobe_generation import (IMAGE_MODEL, WardrobeError, prepare_wardrobe,
                                        validate_wardrobe_references)

KEY = 'sk-test-wardrobe-not-a-real-credential'
COMMIT = 'a' * 40
FRAME = 'data:image/jpeg;base64,' + base64.b64encode(b'\xff\xd8\xffprivate-source-frame\xff\xd9').decode()


def png(color):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(b'\0' + bytes(color))) + chunk(b'IEND', b'')


class WardrobeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.site = self.root / 'site'
        (self.site / 'data').mkdir(parents=True)
        (self.site / 'data/generation-policy.json').write_text(json.dumps({
            'schema_version': 1, 'default_character_group': 'Matthew',
            'allowed_character_groups': ['Matthew'], 'duo_character_groups': ['Matthew', 'Lumen'],
            'duo_generation_status': 'enabled', 'applies_to': 'new_video_generations',
            'allow_existing_remote_recovery': True}))
        self.cast = []
        for i, name in enumerate(('Matthew', 'Lumen')):
            data = png((20 + i, 80, 140))
            path = self.site / ('characters/' + name + '/original.png')
            path.parent.mkdir(parents=True)
            path.write_bytes(data)
            self.cast.append({'id': 'role-' + name.lower(), 'name': name, 'character_group': name,
                'sha256': hashlib.sha256(data).hexdigest(), 'enabled': True,
                'auto_match_eligible': True, 'canonical_for_role': True, 'auto_match_blockers': [],
                'cast_type': 'solo', 'material_group': 'male', 'asset_kind': 'single_character',
                'image_url': 'https://raw.githubusercontent.com/yjr927/idore_tools/' + COMMIT + '/site/characters/' + name + '/original.png'})
        self.source = {'id': 'tiktok-7708009813573209351',
            'url': 'https://www.tiktok.com/@shob777/video/7708009813573209351',
            'source_kind': 'chatgpt_work', 'original_watched': True, 'participant_count': 1,
            'checks': {'solo': True}, 'transformation': 'none'}
        self.item = {'id': 'task-source', 'source_id': self.source['id'], 'source_url': self.source['url']}
        self.document = {'items': [self.item]}
        self.env = {'GITHUB_ACTIONS': 'true', 'GITHUB_RUN_ATTEMPT': '1', 'OPENROUTER_API_KEY': KEY}
        self.snapshots, self.vision_calls, self.image_calls = [], [], []

    def save(self, document):
        self.snapshots.append(copy.deepcopy(document))
        return COMMIT

    def loader(self, source, scratch, env):
        return {'sha256': 'b' * 64, 'frames': [FRAME] * 4}

    def duo_window(self):
        self.item['wardrobe_source_window'] = {'source_sha256': 'b' * 64, 'start_seconds': 6, 'duration': 6}

    def vision(self, request, **kwargs):
        self.vision_calls.append(request)
        persisted = self.snapshots[-1]['items'][0]
        self.assertTrue(persisted['wardrobe_reserved_at'])
        self.assertEqual(persisted['wardrobe_state']['analysis']['status'], 'reserved')
        payload = json.loads(request.data)
        mapping = json.loads(payload['input'][0]['content'][0]['text'])['role_mapping']
        self.assertEqual(request.full_url, 'https://openrouter.ai/api/v1/responses')
        self.assertEqual(request.get_header('Authorization'), 'Bearer ' + KEY)
        self.assertEqual([p['image_url'] for p in payload['input'][0]['content'] if p['type'] == 'input_image'], [FRAME] * 4)
        outfits = [{'character_id': row['character_id'], 'track_id': row['track_id'],
            'clothing_description': ('Black suit jacket, white shirt, blue tie, grey trousers and black shoes.' if i == 0
                                     else 'Green jacket, cream trousers and white shoes.'),
            'confidence': .95, 'complete': True} for i, row in enumerate(mapping)]
        return 200, {}, json.dumps({'status': 'completed', 'output_text': json.dumps({'outfits': outfits})}).encode()

    def image(self, payload, key):
        self.image_calls.append(copy.deepcopy(payload))
        self.assertEqual(key, KEY)
        self.assertEqual(payload['model'], IMAGE_MODEL)
        self.assertEqual(len(payload['input_references']), 1)
        self.assertNotIn(FRAME, json.dumps(payload))
        encoded = payload['input_references'][0]['image_url']['url']
        original = base64.b64decode(encoded.split(',', 1)[1])
        character = next(c for c in self.cast if c['sha256'] == hashlib.sha256(original).hexdigest())
        self.assertEqual(self.snapshots[-1]['items'][0]['wardrobe_state']['images'][character['id']]['status'], 'reserved')
        return png((200, 20 + len(self.image_calls), 20)), 'image/png'

    def prepare(self, cast=None, **kwargs):
        options = {'site': self.site, 'env': self.env, 'source_loader': self.loader,
                   'request_fn': self.vision, 'image_generator': self.image}
        options.update(kwargs)
        return prepare_wardrobe(self.document, self.item, self.source, cast or self.cast[:1],
                                self.root / 'private-scratch', options.pop('save', self.save), **options)

    def test_mandatory_single_outfit_uses_actual_frames_and_only_original_identity_for_seedream(self):
        refs = self.prepare()
        self.assertEqual(len(self.vision_calls), 1)
        self.assertEqual(len(self.image_calls), 1)
        self.assertEqual(refs[0]['character_id'], self.cast[0]['id'])
        self.assertEqual(refs[0]['original_sha256'], self.cast[0]['sha256'])
        self.assertEqual(refs[0]['track_id'], 'single')
        self.assertEqual(refs[0]['image_url'], refs[0]['pinned_image_url'])
        self.assertIn('/' + COMMIT + '/site/generated/wardrobe-', refs[0]['image_url'])
        self.assertTrue((self.site / refs[0]['image_path']).is_file())
        self.assertEqual(self.item['status'], 'wardrobe_ready')
        self.assertEqual(self.item['stage'], 'wardrobe')
        public = json.dumps(self.document)
        for private in (KEY, FRAME, str(self.root / 'private-scratch'), 'data:image/'):
            self.assertNotIn(private, public)
        self.assertEqual(self.prepare(env=dict(self.env, OPENROUTER_API_KEY='')), refs)
        self.assertEqual((len(self.vision_calls), len(self.image_calls)), (1, 1))

    def test_duo_preserves_order_and_separate_original_faces(self):
        self.source.update(participant_count=2, checks={'solo': False})
        self.duo_window()
        refs = self.prepare(self.cast)
        self.assertEqual([r['name'] for r in refs], ['Matthew', 'Lumen'])
        self.assertEqual([r['track_id'] for r in refs], ['left_start', 'right_start'])
        self.assertEqual(len(self.vision_calls), 1)
        self.assertEqual(len(self.image_calls), 2)
        self.assertIn('Black suit', self.image_calls[0]['prompt'])
        self.assertIn('Green jacket', self.image_calls[1]['prompt'])
        self.assertEqual(self.item['wardrobe_binding']['source_window'], self.item['wardrobe_source_window'])
        payload = json.loads(self.vision_calls[0].data)
        self.assertIn('initially left IN THAT WINDOW', payload['instructions'])
        self.assertEqual(json.loads(payload['input'][0]['content'][0]['text'])['source_window']['start_seconds'], 6)
        self.assertNotEqual(refs[0]['sha256'], refs[1]['sha256'])
        with self.assertRaises(PipelineError):
            self.prepare(list(reversed(self.cast)))
        self.assertEqual(len(self.image_calls), 2)

    def test_half_completed_duo_restores_without_regenerating_first_image(self):
        self.source.update(participant_count=2, checks={'solo': False})
        self.duo_window()
        def fail_before_second_post(document):
            images = document['items'][0].get('wardrobe_state', {}).get('images', {})
            if images.get('role-lumen', {}).get('status') == 'reserved':
                raise PipelineError('cloud_step_failed', 'Checkpoint failed.')
            return self.save(document)
        with self.assertRaises(PipelineError) as caught:
            self.prepare(self.cast, save=fail_before_second_post)
        self.assertEqual(caught.exception.code, 'cloud_step_failed')
        self.assertEqual(len(self.image_calls), 1)
        self.document = copy.deepcopy(self.snapshots[-1])
        self.item = self.document['items'][0]
        self.assertEqual(self.item['wardrobe_state']['images']['role-matthew']['status'], 'completed')
        refs = self.prepare(self.cast)
        self.assertEqual(len(refs), 2)
        self.assertEqual((len(self.vision_calls), len(self.image_calls)), (1, 2))

    def test_duo_duplicate_generated_image_is_rejected_without_regeneration(self):
        self.source.update(participant_count=2, checks={'solo': False})
        self.duo_window()
        same_image = png((180, 40, 90))
        def duplicate(payload, key):
            self.image(payload, key)
            return same_image, 'image/png'
        with self.assertRaises(WardrobeError) as caught:
            self.prepare(self.cast, image_generator=duplicate)
        self.assertEqual(caught.exception.code, 'wardrobe_integrity_failed')
        self.assertEqual(len(self.item['wardrobe_references']), 2)
        self.assertEqual(len({r['sha256'] for r in self.item['wardrobe_references']}), 1)
        with self.assertRaises(WardrobeError) as caught:
            validate_wardrobe_references(self.item, self.cast, self.site)
        self.assertEqual(caught.exception.code, 'wardrobe_integrity_failed')
        with self.assertRaises(WardrobeError):
            self.prepare(self.cast, image_generator=duplicate)
        self.assertEqual((len(self.vision_calls), len(self.image_calls)), (1, 2))

    def test_duo_requires_window_and_matching_complete_source_hash_before_payment(self):
        self.source.update(participant_count=2, checks={'solo': False})
        for window in (None, {'source_sha256': 'b' * 64, 'start_seconds': -1, 'duration': 6},
                       {'source_sha256': 'b' * 64, 'start_seconds': True, 'duration': 6},
                       {'source_sha256': 'b' * 64, 'start_seconds': 0, 'duration': 5}):
            if window is None:
                self.item.pop('wardrobe_source_window', None)
            else:
                self.item['wardrobe_source_window'] = window
            with self.subTest(window=window), self.assertRaises(WardrobeError) as caught:
                self.prepare(self.cast)
            self.assertEqual(caught.exception.code, 'wardrobe_material_required')
        self.duo_window()
        with self.assertRaises(WardrobeError) as caught:
            self.prepare(self.cast, source_loader=None)
        self.assertEqual(caught.exception.code, 'wardrobe_material_required')
        def different_source(source, scratch, env):
            return {'sha256': 'c' * 64, 'frames': [FRAME] * 4}
        with self.assertRaises(WardrobeError) as caught:
            self.prepare(self.cast, source_loader=different_source)
        self.assertEqual(caught.exception.code, 'wardrobe_source_unavailable')
        self.assertEqual((self.vision_calls, self.image_calls), ([], []))
        self.assertFalse(self.snapshots)

    def test_paid_duo_window_cannot_change_before_reuse_or_validation(self):
        self.source.update(participant_count=2, checks={'solo': False})
        self.duo_window()
        self.prepare(self.cast)
        self.item['wardrobe_source_window']['start_seconds'] = 12
        with self.assertRaises(WardrobeError) as caught:
            self.prepare(self.cast)
        self.assertEqual(caught.exception.code, 'wardrobe_binding_changed')
        with self.assertRaises(WardrobeError) as caught:
            validate_wardrobe_references(self.item, self.cast, self.site)
        self.assertEqual(caught.exception.code, 'wardrobe_binding_changed')
        self.assertEqual((len(self.vision_calls), len(self.image_calls)), (1, 2))

    def test_checkpoint_failure_propagates_unchanged_before_any_paid_post(self):
        failure = OSError('Private diagnostic must not be converted to a source failure.')
        with self.assertRaises(OSError) as caught:
            self.prepare(save=lambda document: (_ for _ in ()).throw(failure))
        self.assertIs(caught.exception, failure)
        self.assertEqual((self.vision_calls, self.image_calls), ([], []))

    def test_ambiguous_analysis_is_claimed_once_and_never_recharged(self):
        calls = []
        def timeout(request, **kwargs):
            calls.append(request)
            raise TimeoutError(KEY + ' https://private.invalid/signed')
        with self.assertRaises(WardrobeError) as caught:
            self.prepare(request_fn=timeout)
        self.assertEqual(caught.exception.code, 'wardrobe_submission_uncertain')
        self.assertNotIn(KEY, str(caught.exception))
        with self.assertRaises(WardrobeError) as caught:
            self.prepare(request_fn=timeout)
        self.assertEqual(caught.exception.code, 'wardrobe_submission_uncertain')
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.image_calls)

    def test_incomplete_or_identity_bearing_clothing_never_reaches_image_model(self):
        for change, code in [({'complete': False}, 'wardrobe_analysis_incomplete'),
                             ({'confidence': .5}, 'wardrobe_analysis_incomplete'),
                             ({'clothing_description': 'Copy the source face and hair.'}, 'wardrobe_invalid_output')]:
            self.item = {'id': 'fresh', 'source_id': self.source['id'], 'source_url': self.source['url']}
            self.document = {'items': [self.item]}
            def bad(request, **kwargs):
                status, headers, raw = self.vision(request, **kwargs)
                response = json.loads(raw); value = json.loads(response['output_text'])
                value['outfits'][0].update(change); response['output_text'] = json.dumps(value)
                return status, headers, json.dumps(response).encode()
            with self.subTest(change=change), self.assertRaises(WardrobeError) as caught:
                self.prepare(request_fn=bad)
            self.assertEqual(caught.exception.code, code)
        self.assertFalse(self.image_calls)

    def test_completed_or_bound_media_cannot_be_swapped_or_regenerated(self):
        refs = self.prepare()
        self.source['id'] = 'tiktok-7708009813573209352'
        self.source['url'] = self.source['url'].replace('9351', '9352')
        with self.assertRaises(WardrobeError) as caught:
            self.prepare()
        self.assertEqual(caught.exception.code, 'wardrobe_binding_changed')
        (self.site / refs[0]['image_path']).write_bytes(b'changed')
        with self.assertRaises(WardrobeError) as caught:
            validate_wardrobe_references(self.item, self.cast[:1], self.site)
        self.assertEqual(caught.exception.code, 'wardrobe_integrity_failed')
        self.assertEqual((len(self.vision_calls), len(self.image_calls)), (1, 1))

    def test_existing_video_and_workflow_rerun_never_start_new_paid_steps(self):
        for field, value in [('remote_id', 'remote-known'), ('submission_reserved', True), ('video_path', 'generated/old.mp4')]:
            self.item[field] = value
            with self.subTest(field=field), self.assertRaises(WardrobeError) as caught:
                self.prepare()
            self.assertEqual(caught.exception.code, 'wardrobe_existing_video')
            del self.item[field]
        with self.assertRaises(WardrobeError) as caught:
            self.prepare(env=dict(self.env, GITHUB_RUN_ATTEMPT='2'))
        self.assertEqual(caught.exception.code, 'wardrobe_retry_blocked')
        self.assertFalse(self.vision_calls or self.image_calls)

    def test_publish_failure_preserves_received_image_for_free_republication(self):
        def no_commit(document):
            self.save(document)
            return ''
        with self.assertRaises(WardrobeError) as caught:
            self.prepare(save=no_commit)
        self.assertEqual(caught.exception.code, 'wardrobe_publish_failed')
        self.assertEqual(self.item['wardrobe_state']['images']['role-matthew']['status'], 'generated')
        refs = self.prepare()
        self.assertEqual(len(refs), 1)
        self.assertEqual((len(self.vision_calls), len(self.image_calls)), (1, 1))

    def test_rejected_image_preserves_claim_and_safe_provider_code(self):
        def reject(payload, key):
            self.image_calls.append(payload)
            raise PhotoError('quota_exceeded', KEY + ' https://private.invalid/source')
        with self.assertRaises(WardrobeError) as caught:
            self.prepare(image_generator=reject)
        self.assertEqual(caught.exception.code, 'wardrobe_insufficient_quota')
        self.assertNotIn(KEY, str(caught.exception))
        with self.assertRaises(WardrobeError) as caught:
            self.prepare(image_generator=reject)
        self.assertEqual(caught.exception.code, 'wardrobe_submission_uncertain')
        self.assertEqual(len(self.image_calls), 1)


if __name__ == '__main__':
    unittest.main()

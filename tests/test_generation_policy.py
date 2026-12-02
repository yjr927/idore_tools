import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import generation_policy as policy
from scripts import run_agent_motion as motion
from scripts import run_pipeline as runner
from scripts.pipeline_state import PipelineError, match_character


class GenerationPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.site = self.root / 'site'
        (self.site / 'data').mkdir(parents=True)
        self.raw = b'fixture-original-image'
        self.path = self.root / 'material-archive/2026-11-30/Matthew/图片/全身立绘.png'
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(self.raw)
        self.photo = dict(id='matthew-full', name='全身立绘', character_group='Matthew', role_id='matthew',
            image_url='https://raw.githubusercontent.com/yjr927/idore_tools/' + 'a'*40 +
                '/material-archive/2026-11-30/Matthew/图片/全身立绘.png',
            sha256=hashlib.sha256(self.raw).hexdigest(), asset_kind='single_character', enabled=True,
            auto_match_eligible=True, auto_match_blockers=[], material_group='male', cast_type='solo')
        (self.site / 'data/characters.json').write_text(json.dumps({'items':[self.photo]}))

    def test_default_stays_matthew_and_duo_is_separate_without_motion_submission(self):
        self.assertEqual(policy.load_generation_policy(self.site)['default_character_group'], 'Matthew')
        self.assertEqual(policy.load_generation_policy(self.site)['duo_character_groups'], ['Matthew','Lumen'])
        self.assertTrue(policy.character_allowed(self.photo))
        self.assertFalse(policy.character_allowed(dict(self.photo, character_group='Lumen')))
        self.assertFalse(policy.character_allowed(dict(self.photo, character_group='Kai')))
        self.assertEqual(policy.character_identity(self.photo), 'Matthew')
        video = {'material_group':'male','checks':{'solo':False},'participant_count':2,
                 'kind':'hands','original_watched':True,'source_kind':'chatgpt_work'}
        with patch.object(policy, 'SITE', self.site):
            character, state, message = match_character(video, [self.photo])
        self.assertIsNone(character)
        self.assertEqual(state,'waiting_material')
        self.assertIn('Matthew + Lumen',message)

    def enabled_duo(self):
        selected = dict(self.photo, canonical_for_role=True)
        lumen_path = self.root / 'material-archive/2026-11-30/Lumen/图片/全身立绘.png'
        lumen_path.parent.mkdir(parents=True)
        lumen_raw = b'distinct-lumen-original'
        lumen_path.write_bytes(lumen_raw)
        lumen = dict(selected, id='lumen-full', character_group='Lumen', role_id='lumen',
            image_url=selected['image_url'].replace('/Matthew/', '/Lumen/'),
            sha256=hashlib.sha256(lumen_raw).hexdigest())
        (self.site / 'data/generation-policy.json').write_text(json.dumps(dict(policy.DEFAULT, duo_generation_status='enabled')))
        return [selected, lumen]

    def test_enabled_duo_cast_is_fixed_order_and_does_not_admit_lumen_to_solo(self):
        cast = self.enabled_duo()
        self.assertEqual(policy.duo_cast(list(reversed(cast)), self.site), cast)
        self.assertEqual(policy.require_duo_characters(cast, self.site)['duo_generation_status'], 'enabled')
        self.assertFalse(policy.character_allowed(cast[1], policy.load_generation_policy(self.site)))
        self.assertEqual([p['character_group'] for p in motion.approved_photos(cast, self.site)], ['Matthew'])

    def test_duo_rejects_reversed_duplicate_disabled_or_unverified_images(self):
        cast = self.enabled_duo()
        invalid = [list(reversed(cast)), [cast[0], cast[0]],
            [cast[0], dict(cast[1], id=cast[0]['id'])],
            [cast[0], dict(cast[1], sha256=cast[0]['sha256'])]]
        for change in ({'enabled':False}, {'canonical_for_role':False}, {'auto_match_eligible':False},
                       {'auto_match_blockers':['unreviewed']}, {'cast_type':'group'},
                       {'asset_kind':'audio'}, {'image_url':'https://other.example/lumen.png'}):
            invalid.append([cast[0], dict(cast[1], **change)])
        for pair in invalid:
            with self.subTest(pair=pair), self.assertRaises(PipelineError) as blocked:
                policy.require_duo_characters(pair, self.site)
            self.assertEqual(blocked.exception.code, 'duo_material_required')
        with self.assertRaises(PipelineError):
            policy.duo_cast(cast + [dict(cast[1], id='lumen-alternate')], self.site)
        with self.assertRaises(PipelineError):
            policy.duo_cast([cast[0], dict(cast[1], enabled=False)], self.site)

    def test_invalid_saved_policy_fails_closed(self):
        (self.site / 'data/generation-policy.json').write_text('{"schema_version":1}')
        with self.assertRaises(PipelineError):
            policy.require_generation_character(self.photo, site=self.site)

    def test_archive_original_is_local_hash_checked_and_path_confined(self):
        self.assertEqual(motion.source_file(self.site,self.photo),self.path)
        self.assertEqual([p['id'] for p in motion.approved_photos([self.photo,
            dict(self.photo,id='lumen',character_group='Lumen')],self.site)],['matthew-full'])
        for uri in [self.photo['image_url'].replace('a'*40,'main'),self.photo['image_url']+'?x=1',
                    self.photo['image_url'].replace('/Matthew/','/%2e%2e/'),
                    self.photo['image_url'].replace('/Matthew/','/Matthew%252f../')]:
            self.assertIsNone(motion.source_file(self.site,dict(self.photo,image_url=uri)))
        self.path.write_bytes(b'changed')
        self.assertIsNone(motion.source_file(self.site,self.photo))

    def test_manual_generation_requires_enabled_matthew_image_and_rejects_text_or_other_identity(self):
        request={'mode':'frames','first_frame_url':self.photo['image_url']}
        self.assertEqual(policy.manual_generation_character(request,self.site)['id'],'matthew-full')
        for changed in [{'mode':'text'}, {'first_frame_url':'https://example.com/kai.png'},
                        {'last_frame_url':'https://example.com/lumen.png'}]:
            with self.assertRaises(PipelineError):
                policy.manual_generation_character(dict(request,**changed),self.site)

    def test_nonmatthew_new_submission_is_blocked_but_existing_remote_only_recovers(self):
        other=dict(self.photo,character_group='Kai',name='Kai',enabled=False)
        with patch.object(runner,'SITE',self.site), patch('video_service.VideoService') as provider, \
                patch.dict('os.environ',{'OPENROUTER_API_KEY':'fake-test-key'},clear=True):
            with self.assertRaises(PipelineError) as failed:
                runner.render_motion_file({}, {}, other,self.root)
            self.assertEqual(failed.exception.code,'character_policy_mismatch')
            provider.assert_not_called()
            service=provider.return_value
            service.recover.return_value={'id':'existing','status':'completed'}
            runner.render_motion_file({}, {'remote_id':'provider-existing','model':'bytedance/seedance-2.5'},other,self.root)
            service.recover.assert_called_once_with('provider-existing','bytedance/seedance-2.5')
            service.submit.assert_not_called()


if __name__ == '__main__':
    unittest.main()

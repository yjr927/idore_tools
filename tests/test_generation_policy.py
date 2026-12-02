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
        self.assertEqual(policy.load_generation_policy(self.site)['duo_character_groups'], ['Lumen','Matthew'])
        self.assertTrue(policy.character_allowed(self.photo))
        self.assertFalse(policy.character_allowed(dict(self.photo, character_group='Lumen')))
        self.assertFalse(policy.character_allowed(dict(self.photo, character_group='Kai')))
        self.assertEqual(policy.character_identity(self.photo), 'Matthew')
        video = {'material_group':'male','checks':{'solo':False},'original_watched':True,'source_kind':'chatgpt_work'}
        character, state, message = match_character(video, [self.photo])
        self.assertIsNone(character)
        self.assertEqual(state,'waiting_material')
        self.assertIn('Lumen + Matthew',message)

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

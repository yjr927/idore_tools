from contextlib import redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts import verify_duo_motion as diagnostic
from scripts.extract_motion_pose import ExtractionError
from scripts.prepare_motion_source import PreflightStopped
from scripts.resolve_tiktok_reference import TikTokReferenceError
from tests.test_duo_motion import motion

PRIVATE_URL = 'https://media.example/private.mp4?opaque=NEVER_LOG_THIS'


class VerifyDuoMotionTests(unittest.TestCase):
    def setUp(self):
        self.reference = SimpleNamespace(url=PRIVATE_URL, author='vinniebam0', video_id='7712632646970494222')
        self.resolver = Mock(return_value=self.reference)
        self.paths = []
        def downloaded(url, target):
            self.assertEqual(url, PRIVATE_URL)
            self.assertEqual(target.parent.stat().st_mode & 0o777, 0o700)
            target.write_bytes(b'private source bytes')
            target.chmod(0o600)
            self.paths.append(target)
            return {'verified': True}
        self.downloader = Mock(side_effect=downloaded)
        self.selector = Mock(return_value=motion())

    def execute(self):
        result = diagnostic.verify(resolver=self.resolver, downloader=self.downloader, selector=self.selector)
        self.assertTrue(all(not path.parent.exists() for path in self.paths))
        self.assertNotIn(PRIVATE_URL, json.dumps(result))
        return result

    def test_fixed_source_private_scratch_and_complete_two_track_quality(self):
        result = self.execute()
        self.resolver.assert_called_once_with(diagnostic.SOURCE_URL)
        self.assertEqual(result['status'], 'passed')
        self.selector.assert_called_once_with(self.paths[0], self.paths[0].parent / 'models')
        self.assertEqual(result['quality']['track_ids'], ['left_start', 'right_start'])
        self.assertEqual(len(result['quality']['tracks']), 2)
        self.assertFalse(result['quality']['source_pixels_used'])
        self.assertNotIn('"frames":', json.dumps(result))
        self.assertNotIn(str(self.paths[0]), json.dumps(result))

    def test_mismatched_author_or_video_never_downloads_or_extracts(self):
        for field, value in [('author', 'another-person'), ('video_id', '7706633304702848276')]:
            with self.subTest(field=field):
                original = getattr(self.reference, field)
                setattr(self.reference, field, value)
                self.assertEqual(self.execute()['reason'], 'source_identity_mismatch')
                setattr(self.reference, field, original)
        self.downloader.assert_not_called()
        self.selector.assert_not_called()

    def test_download_must_be_verified_before_tracking(self):
        self.downloader.side_effect = None
        self.downloader.return_value = {'verified': False}
        self.assertEqual(self.execute()['reason'], 'reference_download_not_verified')
        self.selector.assert_not_called()

    def test_resolver_download_and_tracking_failures_keep_only_safe_reason_and_diagnostics(self):
        failures = [(self.resolver, TikTokReferenceError('source_unavailable')),
                    (self.downloader, PreflightStopped('reference_download_incomplete')),
                    (self.selector, ExtractionError('duo_no_clear_window', {
                        'motion_revision': diagnostic.MOTION_REVISION,
                        'windows': [{'start_seconds': 18, 'reason': 'source_video_too_short',
                                     'quality': {'observed_frames': 99}}],
                        'url': PRIVATE_URL, 'frames': [b'private pixels'], 'token': 'private-secret'}))]
        for dependency, failure in failures:
            with self.subTest(failure=type(failure).__name__):
                original = dependency.side_effect
                dependency.side_effect = failure
                result = self.execute()
                self.assertEqual(result['status'], 'stopped')
                self.assertEqual(result['reason'], getattr(failure, 'reason', None) or failure.code)
                self.assertNotIn('private-secret', json.dumps(result))
                self.assertNotIn('frames', result.get('quality') or {})
                dependency.side_effect = original

    def test_invalid_or_partial_tracks_cannot_report_passed(self):
        invalid = motion()
        invalid['tracks'][1]['frames'].pop()
        self.selector.return_value = invalid
        self.assertEqual(self.execute()['reason'], 'duo_quality_validation_failed')

    def test_unexpected_exception_text_is_never_logged(self):
        self.selector.side_effect = RuntimeError(PRIVATE_URL + ' secret-key')
        self.assertEqual(self.execute(), {'status': 'stopped', 'reason': 'duo_verification_failed', 'quality': None})

    def test_main_prints_one_safe_json_and_all_failures_exit_one(self):
        for summary, expected in [({'status': 'passed', 'quality': {'source_pixels_used': False}}, 0),
                                  ({'status': 'stopped', 'reason': 'duo_no_clear_window', 'quality': None}, 1)]:
            with self.subTest(status=summary['status']):
                out = io.StringIO()
                def noisy_verify():
                    print(PRIVATE_URL)
                    os.write(2, PRIVATE_URL.encode())
                    return copy.deepcopy(summary)
                with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}, clear=True), \
                        patch.object(diagnostic, 'verify', side_effect=noisy_verify), redirect_stdout(out):
                    self.assertEqual(diagnostic.main([]), expected)
                self.assertEqual(json.loads(out.getvalue()), summary)
                self.assertEqual(len(out.getvalue().splitlines()), 1)

    def test_local_or_parameterized_execution_makes_no_network_call(self):
        for environment, args in [({}, []), ({'GITHUB_ACTIONS': 'true'}, ['https://different.example/video'])]:
            with patch.dict(os.environ, environment, clear=True), patch.object(diagnostic, 'verify') as verify, \
                    redirect_stdout(io.StringIO()) as out:
                self.assertEqual(diagnostic.main(args), 1)
                self.assertEqual(json.loads(out.getvalue())['reason'], 'fixed_github_diagnostic_required')
                verify.assert_not_called()


if __name__ == '__main__':
    unittest.main()

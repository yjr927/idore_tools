"""Window search preserves tracking gates and cannot reopen paid failures."""
import copy
import json
from pathlib import Path
import unittest
from unittest.mock import Mock

from scripts.duo_motion_windows import MOTION_REVISION, select_duo_window
from scripts.extract_motion_pose import ExtractionError
from scripts.run_duo_motion import pending_duo


def complete_motion(start=0):
    # The extractor owns pose validation; this fixture represents its complete,
    # accepted six-second output rather than a collection of partial windows.
    return {
        'schema_version': 2, 'duration': 6, 'fps': 24,
        'tracks': [
            {'track_id': name, 'frames': [{'frame': i, 'measured_track': n} for i in range(144)]}
            for n, name in enumerate(('left_start', 'right_start'))
        ],
        'quality': {'source_pixels_used': False, 'source_start_seconds': start,
                    'window_duration_seconds': 6, 'missing_identity_frames': 0},
    }


class DuoWindowSelectionTests(unittest.TestCase):
    def setUp(self):
        self.source = Path('/private/scratch/original-source.mp4')
        self.models = Path('/private/scratch/pose-models')

    def assert_calls(self, extract, starts):
        self.assertEqual(extract.call_count, len(starts))
        for call, start in zip(extract.call_args_list, starts):
            self.assertEqual(call.args, (self.source, self.models))
            self.assertEqual(call.kwargs, {'start_seconds': start})

    def test_initial_valid_window_returns_full_six_seconds_without_searching_again(self):
        accepted = complete_motion()
        before = copy.deepcopy(accepted)
        extract = Mock(return_value=accepted)
        result = select_duo_window(self.source, self.models, extractor=extract)
        self.assert_calls(extract, [0])
        self.assertIs(result, accepted)
        self.assertEqual(result['tracks'], before['tracks'])
        self.assertEqual((result['duration'], result['fps']), (6, 24))
        self.assertEqual([len(t['frames']) for t in result['tracks']], [144, 144])
        self.assertEqual(result['quality']['window_search'], [{'start_seconds': 0, 'status': 'passed'}])
        self.assertEqual(result['quality']['motion_revision'], MOTION_REVISION)

    def test_only_tracking_gaps_advance_same_source_until_first_complete_window(self):
        failure_quality = {'missing_identity_frames': 4, 'maximum_identity_gap_frames': 3,
                           'window_duration_seconds': 6, 'source_pixels_used': False}
        accepted = complete_motion(6)
        extract = Mock(side_effect=[ExtractionError('duo_performer_tracking_lost', failure_quality),
            ExtractionError('body_tracking_insufficient', {'observed_frames': 90}), accepted])
        result = select_duo_window(self.source, self.models, extractor=extract)
        self.assert_calls(extract, [0, 3, 6])
        self.assertIs(result, accepted)
        self.assertEqual(result['duration'], 6)
        self.assertEqual(result['quality']['source_start_seconds'], 6)
        self.assertEqual(result['quality']['window_search'], [
            {'start_seconds': 0, 'reason': 'duo_performer_tracking_lost', 'quality': failure_quality},
            {'start_seconds': 3, 'reason': 'body_tracking_insufficient', 'quality': {'observed_frames': 90}},
            {'start_seconds': 6, 'status': 'passed'},
        ])

    def test_source_too_short_stops_without_padding_or_searching_later_windows(self):
        for prefix in ([], [ExtractionError('duo_performer_tracking_lost', {'missing_identity_frames': 4})]):
            with self.subTest(previous_failures=len(prefix)):
                short = ExtractionError('source_video_too_short', {'window_duration_seconds': 6,
                    'observed_frames': 131, 'source_pixels_used': False})
                extract = Mock(side_effect=prefix + [short, complete_motion(9)])
                with self.assertRaises(ExtractionError) as caught:
                    select_duo_window(self.source, self.models, extractor=extract)
                self.assertEqual(caught.exception.reason, 'duo_no_clear_window')
                self.assert_calls(extract, [0, 3][:len(prefix) + 1])
                self.assertEqual(caught.exception.quality['windows'][-1]['reason'], 'source_video_too_short')

    def test_ambiguous_identity_extra_performer_and_other_failures_never_get_skipped(self):
        for reason in ('duo_identity_ambiguous', 'duo_initial_sides_ambiguous',
                       'duo_extra_performer_detected', 'duo_duplicate_motion_tracks',
                       'duo_motion_insufficient', 'source_unavailable'):
            for prefix in ([], [ExtractionError('body_tracking_insufficient', {'observed_frames': 80})]):
                with self.subTest(reason=reason, previous_failures=len(prefix)):
                    stop = ExtractionError(reason, {'frame_index': 12})
                    extract = Mock(side_effect=prefix + [stop, complete_motion(9)])
                    with self.assertRaises(ExtractionError) as caught:
                        select_duo_window(self.source, self.models, extractor=extract)
                    self.assertIs(caught.exception, stop)
                    self.assert_calls(extract, [0, 3][:len(prefix) + 1])

    def test_all_seven_gaps_stop_with_bounded_numeric_diagnostics(self):
        failures = [ExtractionError('duo_performer_tracking_lost' if n % 2 else 'body_tracking_insufficient',
            {'source_pixels_used': False, 'requested_start_seconds': start, 'window_duration_seconds': 6,
             'observed_frames': 80 + n, 'missing_identity_frames': 4})
            for n, start in enumerate((0, 3, 6, 9, 12, 15, 18))]
        extract = Mock(side_effect=failures)
        with self.assertRaises(ExtractionError) as caught:
            select_duo_window(self.source, self.models, extractor=extract)
        self.assert_calls(extract, [0, 3, 6, 9, 12, 15, 18])
        self.assertEqual(caught.exception.reason, 'duo_no_clear_window')
        diagnostics = caught.exception.quality
        self.assertEqual(diagnostics['motion_revision'], MOTION_REVISION)
        self.assertEqual(len(diagnostics['windows']), 7)
        self.assertEqual([v['quality'] for v in diagnostics['windows']], [e.quality for e in failures])
        encoded = json.dumps(diagnostics)
        self.assertLess(len(encoded), 5000)
        for private_value in (str(self.source), str(self.models), 'http', 'data:image', 'frames'):
            if private_value == 'frames':
                self.assertNotIn('"frames":', encoded)
            else:
                self.assertNotIn(private_value, encoded)

    def test_unexpected_extractor_exception_is_not_converted_to_a_searchable_gap(self):
        failure = RuntimeError('extractor crashed')
        extract = Mock(side_effect=failure)
        with self.assertRaises(RuntimeError) as caught:
            select_duo_window(self.source, self.models, extractor=extract)
        self.assertIs(caught.exception, failure)
        self.assert_calls(extract, [0])


class DuoMotionRevisionRetryTests(unittest.TestCase):
    def failed(self, **changes):
        return dict({'id': 'duo-2026-12-02-morning', 'generation_method': 'duo_motion',
            'status': 'needs_attention', 'error_code': 'duo_performer_tracking_lost',
            'motion_revision': 'old-motion-revision', 'source_id': 'same-reference'}, **changes)

    def test_unpaid_old_tracking_failure_gets_one_retry_per_new_motion_revision(self):
        for reason in ('duo_performer_tracking_lost', 'body_tracking_insufficient', 'duo_no_clear_window'):
            for old_revision in (None, 'duo-observed-windows-v1', 'previous-motion-revision'):
                with self.subTest(reason=reason, old_revision=old_revision):
                    row = self.failed(error_code=reason, motion_revision=old_revision)
                    doc = {'items': [row]}
                    original = copy.deepcopy(doc)
                    self.assertIs(pending_duo(doc), row)
                    self.assertEqual(doc, original)  # Selection never mutates the paid checkpoint.
                    # The producer stamps its attempted algorithm before work. A
                    # failed attempt is no longer eligible under that revision.
                    row['motion_revision'] = MOTION_REVISION
                    self.assertIsNone(pending_duo(doc))

    def test_any_paid_plan_or_video_checkpoint_prevents_reopening_failed_motion(self):
        for checkpoint in ({'plan_reserved_at': '2026-12-02T17:00:00Z'},
                           {'agent_plan': {'caption': 'Previously paid plan'}},
                           {'submission_reserved': True}, {'remote_id': 'existing-paid-remote'}):
            with self.subTest(checkpoint=checkpoint):
                row = self.failed(**checkpoint)
                original = copy.deepcopy(row)
                self.assertIsNone(pending_duo({'items': [row]}))
                self.assertEqual(row, original)

    def test_same_revision_unknown_failures_finished_and_other_methods_stay_excluded(self):
        variants = [{'motion_revision': MOTION_REVISION},
            {'error_code': 'duo_no_clear_window', 'motion_revision': MOTION_REVISION},
            {'error_code': 'duo_identity_ambiguous'}, {'error_code': 'duo_extra_performer_detected'},
            {'error_code': 'submission_uncertain'}, {'error_code': 'provider_error'},
            {'error_code': None}, {'video_path': 'generated/completed.mp4'},
            {'generation_method': 'agent_motion'}, {'status': 'rejected'}]
        for changes in variants:
            with self.subTest(changes=changes):
                self.assertIsNone(pending_duo({'items': [self.failed(**changes)]}))

    def test_active_existing_remote_recovery_is_preserved_and_not_treated_as_failed_retry(self):
        recovering = self.failed(status='generating_video', remote_id='existing-remote',
                                  motion_revision=MOTION_REVISION)
        self.assertIs(pending_duo({'items': [recovering]}), recovering)
        recovering['video_path'] = 'generated/completed.mp4'
        self.assertIsNone(pending_duo({'items': [recovering]}))

    def test_selector_skips_ineligible_failures_and_returns_only_first_available_row(self):
        excluded = [self.failed(motion_revision=MOTION_REVISION), self.failed(plan_reserved_at='reserved'),
                    self.failed(error_code='unknown_failure')]
        eligible = self.failed(id='eligible-old-tracking-failure')
        later = self.failed(id='another-tracking-failure')
        self.assertIs(pending_duo({'items': excluded + [eligible, later]}), eligible)
        self.assertIsNone(pending_duo({}))


if __name__ == '__main__':
    unittest.main()

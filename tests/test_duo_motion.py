import copy
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from scripts import extract_duo_motion_pose as duo
from scripts import extract_motion_pose as solo
from scripts import render_duo_motion_clay as clay


def body(x, wave=0):
    output = {}
    for side, sign in [('left', -1), ('right', 1)]:
        for name, y, spread in [('shoulder', .30, .06), ('elbow', .42, .08), ('wrist', .54, .10),
                              ('hip', .58, .04), ('knee', .74, .04), ('ankle', .90, .04)]:
            output[side + '_' + name] = [x + sign * spread,
                y + (wave if name == 'wrist' and side == 'left' else 0), .02, .95]
    output['head_center'] = [x, .20, 0, .95]
    return output


def landmark(x, y, z=0):
    return SimpleNamespace(x=x, y=y, z=z, visibility=.95, presence=.95)


def pose_landmarks(value):
    result = [landmark(.5, .5) for _ in range(33)]
    for name, index in solo.BODY_INDICES.items():
        result[index] = landmark(*value[name][:3])
    result[7] = result[8] = landmark(*value['head_center'][:3])
    return result


def motion():
    tracker, raw = duo.DuoTracker(), [[], []]
    for index in range(144):
        observed = [body(.28, (index % 24) * .001), body(.72, -(index % 24) * .002)]
        ordered = tracker.step(observed[::-1] if index % 2 else observed, index)
        for track, measured in zip(raw, ordered):
            track.append({'body': measured, 'hands': {'left': None, 'right': None}})
    return duo.finalize_duo_motion(raw, tracker, source_fps=30)


class DuoMotionTests(unittest.TestCase):
    def test_reordered_detections_preserve_two_distinct_measured_dances(self):
        data = motion()
        self.assertEqual(data['schema_version'], 2)
        self.assertEqual([t['track_id'] for t in data['tracks']], ['left_start', 'right_start'])
        self.assertEqual([len(t['frames']) for t in data['tracks']], [144, 144])
        first, second = [t['frames'][12]['body']['left_wrist'] for t in data['tracks']]
        self.assertLess(first[0], second[0])
        self.assertGreater(first[1], second[1])
        self.assertFalse(data['quality']['source_pixels_used'])
        self.assertEqual(clay.validate_duo_motion(data), data)

    def test_ids_follow_motion_when_dancers_exchange_screen_sides(self):
        tracker = duo.DuoTracker()
        for index in range(8):
            left = body(.2 + index * .08)
            right = body(.8 - index * .08)
            # Visible vertical separation keeps the paths unambiguous during
            # a horizontal crossing; fully overlapping bodies must stop.
            for point in right.values():
                point[1] -= .14
            selected = tracker.step([right, left] if index % 2 else [left, right], index)
            self.assertIsNotNone(selected)
            self.assertAlmostEqual(duo.center(selected[0])[0], .2 + index * .08)
            self.assertAlmostEqual(duo.center(selected[1])[0], .8 - index * .08)
        self.assertGreater(duo.center(selected[0])[0], duo.center(selected[1])[0])

    def test_ambiguous_occlusion_and_third_performer_fail_closed(self):
        tracker = duo.DuoTracker()
        tracker.step([body(.28), body(.72)], 0)
        for index in range(1, 4):
            self.assertIsNone(tracker.step([], index))
        with self.assertRaises(solo.ExtractionError):
            tracker.step([], 4)
        tracker = duo.DuoTracker()
        tracker.step([body(.28), body(.72)], 0)
        with self.assertRaisesRegex(solo.ExtractionError, 'duo_identity_ambiguous'):
            tracker.step([body(.5), body(.5)], 1)
        with self.assertRaisesRegex(solo.ExtractionError, 'duo_extra_performer_detected'):
            duo.DuoTracker().step([body(.2), body(.5), body(.8)], 0)
        with self.assertRaisesRegex(solo.ExtractionError, 'duo_extra_performer_detected'):
            duo.DuoTracker().step([body(.2), body(.8), {'left_shoulder':[.5,.3,0,.9],
                                    'right_shoulder':[.6,.3,0,.9]}], 0)

    def test_approaching_then_reversing_cannot_silently_swap_character_ids(self):
        tracker = duo.DuoTracker()
        for index, x in enumerate((.2, .28, .36, .44)):
            selected = tracker.step([body(x, .05), body(1 - x, -.05)], index)
            self.assertAlmostEqual(duo.center(selected[0])[0], x)
        with self.assertRaisesRegex(solo.ExtractionError, 'duo_identity_ambiguous'):
            tracker.step([body(.36, .05), body(.64, -.05)], 4)

    def test_static_or_ambiguous_tracks_cannot_be_finalized_into_a_duo_video(self):
        tracker, raw = duo.DuoTracker(), [[], []]
        for index in range(144):
            ordered = tracker.step([body(.28), body(.72)], index)
            for track, observed in zip(raw, ordered):
                track.append({'body':observed, 'hands':{'left':None,'right':None}})
        with self.assertRaisesRegex(solo.ExtractionError, 'duo_performer_motion_missing'):
            duo.finalize_duo_motion(raw, tracker, source_fps=24)
        tracker.ambiguous_frames = [10]
        with self.assertRaisesRegex(solo.ExtractionError, 'duo_identity_ambiguous'):
            duo.finalize_duo_motion(raw, tracker, source_fps=24)

    def test_four_hands_are_assigned_globally_without_partner_duplication(self):
        people = [body(.28), body(.72)]
        hands = []
        for person in people:
            for side in ('left', 'right'):
                wrist = person[side + '_wrist']
                hands.append([landmark(wrist[0] + i * .0001, wrist[1] - i * .0001, .001 * i)
                              for i in range(21)])
        result, ambiguous = duo.assign_duo_hands(people, list(reversed(hands)))
        self.assertFalse(ambiguous)
        self.assertEqual(len({result[t][s][0][0] for t in range(2) for s in ('left', 'right')}), 4)
        for track in range(2):
            for side in ('left', 'right'):
                self.assertEqual(result[track][side][0][:3], people[track][side + '_wrist'][:3])
        people[1]['left_wrist'] = people[0]['right_wrist']
        result, ambiguous = duo.assign_duo_hands(people, [hands[1]])
        self.assertTrue(ambiguous)
        self.assertTrue(all(hand is None for track in result for hand in track.values()))

    def test_renderer_rejects_duplicate_tracks_and_uncertain_identity_provenance(self):
        for mutate in [lambda d: d['tracks'][1].update(frames=copy.deepcopy(d['tracks'][0]['frames'])),
                       lambda d: d['quality'].update(missing_identity_frames=[10, 11, 12, 13]),
                       lambda d: d['quality'].update(identity_switches_allowed=True),
                       lambda d: d['quality'].update(ambiguous_identity_frames=[10], missing_identity_frames=[10]),
                       lambda d: d['tracks'][1]['quality']['body']['left_wrist'].update(coverage=.5),
                       lambda d: d['tracks'][1].update(quality='invalid'),
                       lambda d: d['tracks'][0]['frames'][0]['body'].update(nose=[.5, .2, 0, .95]),
                       lambda d: d['tracks'][1]['frames'][10].update(t=0)]:
            data = motion()
            mutate(data)
            with self.assertRaises(ValueError):
                clay.validate_duo_motion(data)

    def test_shared_coordinate_plane_preserves_relative_spacing_and_independent_gestures(self):
        data = motion()
        left, right = [clay.measured_frame(t['frames'][12]) for t in data['tracks']]
        self.assertAlmostEqual(right['head_center'][0] - left['head_center'][0], (.72 - .28) * 576 / 1024)
        self.assertNotEqual(left['left_wrist'][2], right['left_wrist'][2])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'duo.json'
            duo.write_motion(path, data)
            self.assertEqual(clay.load_duo_motion(path), data)
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(clay.main(['--input', str(path), '--validate-only']), 0)
            summary = json.loads(output.getvalue())
            self.assertFalse(summary['subtitles'])
            self.assertFalse(summary['text_overlay'])
            self.assertFalse(summary['source_pixels_used'])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def _cpu_fixture(self, start_seconds=0, total_source_frames=780, weak_second_shoulder=False, extra_pose=False):
        options, timestamps = {}, {'pose': [], 'hands': []}
        sampled = {'pose': [], 'hands': []}
        class Task:
            def __init__(self, kind): self.kind = kind
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def detect_for_video(self, image, stamp):
                assert self.kind == 'hands', 'Body observations must not use VIDEO association'
                timestamps[self.kind].append(stamp)
                sampled[self.kind].append(image['data'].source_index)
                return SimpleNamespace(hand_landmarks=[])
            def detect(self, image):
                assert self.kind == 'pose', 'Hands retain their original VIDEO context'
                timestamps[self.kind].append(None)
                sampled[self.kind].append(image['data'].source_index)
                index = len(timestamps['pose']) - 1
                poses = [pose_landmarks(body(.28, index % 20 * .001)), pose_landmarks(body(.72, -index % 20 * .001))]
                if weak_second_shoulder:
                    poses[1][solo.BODY_INDICES['left_shoulder']].visibility = .1
                if extra_pose:
                    poses.append(pose_landmarks(body(.5)))
                return SimpleNamespace(pose_landmarks=poses[::-1] if index % 2 else poses)
        class Capture:
            def __init__(self): self.index = -1
            def isOpened(self): return True
            def get(self, code): return 30.
            def read(self):
                self.index += 1
                if self.index >= total_source_frames:
                    return False, None
                options['decoded_frames'] = self.index + 1
                return True, SimpleNamespace(shape=(1024, 576, 3), source_index=self.index)
            def release(self): options['released'] = True
        class Base:
            Delegate = SimpleNamespace(CPU='CPU')
            def __init__(self, **kwargs): self.settings = kwargs
        def create(kind, value):
            options[kind] = value
            return Task(kind)
        cv2 = SimpleNamespace(VideoCapture=lambda p: Capture(), CAP_PROP_FPS=1,
            COLOR_BGR2RGB=2, cvtColor=lambda frame, code: frame)
        vision = SimpleNamespace(RunningMode=SimpleNamespace(VIDEO='VIDEO', IMAGE='IMAGE'),
            PoseLandmarkerOptions=lambda **kw: kw, HandLandmarkerOptions=lambda **kw: kw,
            PoseLandmarker=SimpleNamespace(create_from_options=lambda op: create('pose', op)),
            HandLandmarker=SimpleNamespace(create_from_options=lambda op: create('hands', op)))
        mp = SimpleNamespace(tasks=SimpleNamespace(vision=vision, BaseOptions=Base),
            Image=lambda **kw: kw, ImageFormat=SimpleNamespace(SRGB=1))
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'private.mp4'
            path.write_bytes(b'\x00\x00\x00\x20ftyp' + b'x' * 24)
            models = {name: Path(temporary) / name for name in solo.MODEL_URLS}
            self.cpu_options = options
            with patch.dict('sys.modules', {'cv2': cv2, 'mediapipe': mp}), patch.object(duo, 'ensure_models', return_value=models):
                result = duo.extract_duo_motion(path, temporary, start_seconds=start_seconds)
        return result, options, timestamps, sampled

    def test_image_pose_observations_keep_identity_across_reordering_and_hands_video_timestamps(self):
        result, options, timestamps, sampled = self._cpu_fixture()
        self.assertEqual(options['pose']['running_mode'], 'IMAGE')
        self.assertTrue(options['pose']['base_options'].settings['model_asset_path'].endswith('pose_landmarker_full.task'))
        self.assertEqual(options['pose']['num_poses'], 3)  # extra-person detection guard
        for setting in ('min_pose_detection_confidence', 'min_pose_presence_confidence', 'min_tracking_confidence'):
            self.assertEqual(options['pose'][setting], .5)
        self.assertEqual(options['hands']['running_mode'], 'VIDEO')
        self.assertEqual(options['hands']['num_hands'], 4)
        self.assertTrue(options['released'])
        self.assertEqual(timestamps['pose'], [None] * 144)
        self.assertEqual(timestamps['hands'], [round(index * 1000 / 24) for index in range(144)])
        self.assertEqual(sampled['pose'], sampled['hands'])
        self.assertEqual(sampled['pose'][0], 0)
        self.assertEqual(clay.validate_duo_motion(result), result)
        self.assertTrue(result['quality']['pose_image_mode'])
        for left, right in zip(result['tracks'][0]['frames'], result['tracks'][1]['frames']):
            self.assertLess(left['body']['left_shoulder'][0], right['body']['left_shoulder'][0])

    def test_image_mode_still_rejects_third_pose_before_exporting_any_motion(self):
        with self.assertRaisesRegex(solo.ExtractionError, 'duo_extra_performer_detected') as caught:
            self._cpu_fixture(extra_pose=True)
        self.assertEqual(caught.exception.quality['detected_pose_count'], 3)
        self.assertTrue(caught.exception.quality['pose_image_mode'])
        self.assertEqual(caught.exception.quality['frame_index'], 0)
        self.assertIsNone(caught.exception.quality['initial_assignment_frame'])
        self.assertTrue(self.cpu_options['released'])

    def test_offsets_decode_the_real_continuous_source_window_with_unchanged_quality(self):
        for start in (3, 18, .125):
            with self.subTest(start_seconds=start):
                result, options, timestamps, sampled = self._cpu_fixture(start_seconds=start)
                first = round(start * 30)
                expected = [first + round(index / 24 * 30) for index in range(144)]
                self.assertEqual(sampled['pose'], expected)
                self.assertEqual(sampled['hands'], expected)
                self.assertEqual(options['decoded_frames'], expected[-1] + 1)
                self.assertEqual(timestamps['pose'], [None] * 144)
                self.assertEqual(timestamps['hands'], [round(index * 1000 / 24) for index in range(144)])
                self.assertEqual([result[k] for k in ('fps', 'duration', 'performer_count')], [24, 6, 2])
                self.assertEqual(result['quality']['requested_start_seconds'], start)
                self.assertEqual(result['quality']['source_start_seconds'], round(first / 30, 6))
                self.assertEqual(result['quality']['source_start_frame'], first)
                self.assertEqual(result['quality']['source_end_frame'], expected[-1])
                self.assertEqual(result['quality']['maximum_identity_gap_frames'], 3)
                self.assertEqual(result['quality']['initial_assignment_frame'], 0)
                self.assertTrue(all(len(track['frames']) == 144 for track in result['tracks']))
                self.assertEqual(clay.validate_duo_motion(result), result)
                self.assertTrue(options['released'])

    def test_offset_cannot_pad_or_repeat_frames_beyond_the_original_video(self):
        with self.assertRaisesRegex(solo.ExtractionError, 'source_video_too_short') as caught:
            self._cpu_fixture(start_seconds=3, total_source_frames=269)
        self.assertEqual(caught.exception.quality['source_start_frame'], 90)
        self.assertEqual(caught.exception.quality['source_frame_index'], 268)
        self.assertEqual(caught.exception.quality['frame_index'], 143)
        self.assertEqual(caught.exception.quality['window_duration_seconds'], 6)
        self.assertTrue(self.cpu_options['released'])

    def test_lost_dancer_reports_safe_counts_and_offset_without_relaxing_the_gate(self):
        with self.assertRaisesRegex(solo.ExtractionError, 'duo_performer_tracking_lost') as caught:
            self._cpu_fixture(start_seconds=3, weak_second_shoulder=True)
        quality = caught.exception.quality
        self.assertEqual(quality['frame_index'], 3)
        self.assertEqual(quality['source_frame_index'], 94)
        self.assertEqual(quality['source_start_frame'], 90)
        self.assertEqual(quality['detected_pose_count'], 2)
        self.assertEqual(quality['usable_body_count'], 1)
        self.assertEqual(sorted(quality['core_joint_counts']), [5, 6])
        self.assertEqual(sorted(quality['both_shoulders_present']), [False, True])
        self.assertIsNone(quality['initial_assignment_frame'])
        self.assertEqual(quality['missing_frames'], [0, 1, 2, 3])
        self.assertFalse(quality['identity_switches_allowed'])
        self.assertEqual(quality['failure_stage'], 'usable_body_count')
        encoded = json.dumps(quality)
        for forbidden in ('http', 'private.mp4', 'pose_landmarks', '"image":', 'data:image', 'landmark_coordinates'):
            self.assertNotIn(forbidden, encoded)

    def test_invalid_start_times_fail_before_model_or_video_access(self):
        with patch.object(duo, 'ensure_models') as models:
            for start in (-1, float('nan'), float('inf'), True, '3', 601):
                with self.subTest(start=start), self.assertRaisesRegex(solo.ExtractionError, 'invalid_start_seconds'):
                    duo.extract_duo_motion('/missing/private.mp4', '/missing/models', start_seconds=start)
            models.assert_not_called()


if __name__ == '__main__':
    unittest.main()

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

    def test_cpu_pipeline_configures_multiple_poses_and_four_hands_for_all_timestamps(self):
        options, timestamps = {}, {'pose': [], 'hands': []}
        class Task:
            def __init__(self, kind): self.kind = kind
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def detect_for_video(self, image, stamp):
                timestamps[self.kind].append(stamp)
                if self.kind == 'hands':
                    return SimpleNamespace(hand_landmarks=[])
                index = len(timestamps['pose']) - 1
                poses = [pose_landmarks(body(.28, index % 20 * .001)), pose_landmarks(body(.72, -index % 20 * .001))]
                return SimpleNamespace(pose_landmarks=poses[::-1] if index % 2 else poses)
        class Capture:
            def isOpened(self): return True
            def get(self, code): return 30.
            def read(self): return True, SimpleNamespace(shape=(1024, 576, 3))
            def release(self): options['released'] = True
        class Base:
            Delegate = SimpleNamespace(CPU='CPU')
            def __init__(self, **kwargs): self.settings = kwargs
        def create(kind, value):
            options[kind] = value
            return Task(kind)
        cv2 = SimpleNamespace(VideoCapture=lambda p: Capture(), CAP_PROP_FPS=1,
            COLOR_BGR2RGB=2, cvtColor=lambda frame, code: frame)
        vision = SimpleNamespace(RunningMode=SimpleNamespace(VIDEO='VIDEO'),
            PoseLandmarkerOptions=lambda **kw: kw, HandLandmarkerOptions=lambda **kw: kw,
            PoseLandmarker=SimpleNamespace(create_from_options=lambda op: create('pose', op)),
            HandLandmarker=SimpleNamespace(create_from_options=lambda op: create('hands', op)))
        mp = SimpleNamespace(tasks=SimpleNamespace(vision=vision, BaseOptions=Base),
            Image=lambda **kw: kw, ImageFormat=SimpleNamespace(SRGB=1))
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'private.mp4'
            path.write_bytes(b'\x00\x00\x00\x20ftyp' + b'x' * 24)
            models = {name: Path(temporary) / name for name in solo.MODEL_URLS}
            with patch.dict('sys.modules', {'cv2': cv2, 'mediapipe': mp}), patch.object(duo, 'ensure_models', return_value=models):
                result = duo.extract_duo_motion(path, temporary)
        self.assertEqual(options['pose']['num_poses'], 3)  # extra-person detection guard
        self.assertEqual(options['hands']['num_hands'], 4)
        self.assertTrue(options['released'])
        self.assertEqual(timestamps['pose'], timestamps['hands'])
        self.assertEqual(len(set(timestamps['pose'])), 144)
        self.assertEqual(timestamps['pose'][-1], 5958)
        self.assertEqual(clay.validate_duo_motion(result), result)


if __name__ == '__main__':
    unittest.main()

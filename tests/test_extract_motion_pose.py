import copy
from contextlib import redirect_stdout
import io
import json
import math
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from scripts import extract_motion_pose as motion


def point(x, y, z=0.0, confidence=0.95):
    return SimpleNamespace(x=x, y=y, z=z, visibility=confidence, presence=confidence)


def body():
    return {name: [0.3 if name.startswith("left") else 0.7,
                   0.3 if name.endswith("shoulder") else 0.5 if name.endswith("elbow") else 0.7,
                   0.1, 0.95] for name in motion.CORE_JOINTS}


def frames():
    return [{"body": body(), "hands": {"left": None, "right": None}}
            for _ in range(motion.FRAME_COUNT)]


def hand(x, y, z=0.0):
    return [point(x + index * 0.001, y - index * 0.001, z - index * 0.001)
            for index in range(21)]


class MotionExtractionTests(unittest.TestCase):
    def _cpu_window_fixture(self, *, start_seconds=0, source_fps=30.,
                            total_source_frames=800, weak_core_until=None, selector=False):
        """Tokenized decoded frames expose seeking, repetition and lost tails."""
        statistics = {"captures": [], "samples": [], "timestamps": []}
        self.window_statistics = statistics
        class Capture:
            def __init__(self):
                self.index, self.released = -1, False
                statistics["captures"].append(self)
            def isOpened(self): return True
            def get(self, key): return source_fps
            def read(self):
                if self.index + 1 >= total_source_frames:
                    return False, None
                self.index += 1
                return True, SimpleNamespace(shape=(1024, 576, 3), source_index=self.index)
            def release(self): self.released = True
        class Task:
            def __init__(self, name): self.name = name
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def detect_for_video(self, image, timestamp):
                if self.name != "body":
                    return SimpleNamespace(hand_landmarks=[])
                source_index = image["data"].source_index
                statistics["samples"].append(source_index)
                statistics["timestamps"].append(timestamp)
                landmarks = [point(.5, .9, confidence=.1) for _ in range(33)]
                for name, value in body().items():
                    landmarks[motion.BODY_INDICES[name]] = point(*value[:3])
                if weak_core_until is not None and source_index < weak_core_until:
                    landmarks[motion.BODY_INDICES["right_elbow"]].visibility = .1
                return SimpleNamespace(pose_landmarks=[landmarks])
        class Base:
            Delegate = SimpleNamespace(CPU="CPU")
            def __init__(self, **kwargs): pass
        cv2 = SimpleNamespace(VideoCapture=lambda path: Capture(), CAP_PROP_FPS=1,
                             COLOR_BGR2RGB=2, cvtColor=lambda frame, code: frame)
        vision = SimpleNamespace(RunningMode=SimpleNamespace(VIDEO="VIDEO", IMAGE="IMAGE"),
            PoseLandmarkerOptions=lambda **kw: kw, HandLandmarkerOptions=lambda **kw: kw,
            PoseLandmarker=SimpleNamespace(create_from_options=lambda options: Task("body")),
            HandLandmarker=SimpleNamespace(create_from_options=lambda options: Task("hands")))
        mp = SimpleNamespace(tasks=SimpleNamespace(vision=vision, BaseOptions=Base),
                             Image=lambda **kw: kw, ImageFormat=SimpleNamespace(SRGB=1))
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "private-source.mp4"
            source.write_bytes(b"\x00\x00\x00\x20ftyp" + b"x" * 24)
            model_paths = {name: Path(directory) / name for name in motion.MODEL_URLS}
            with patch.dict("sys.modules", {"cv2": cv2, "mediapipe": mp}), \
                    patch.object(motion, "ensure_models", return_value=model_paths), \
                    patch.object(motion, "recover_crop_hands", side_effect=lambda body, assigned, *rest: assigned):
                if selector:
                    from scripts.solo_motion_windows import select_solo_window
                    result = select_solo_window(source, directory)
                else:
                    result = motion.extract_motion(source, directory, start_seconds=start_seconds)
        return result, statistics

    def test_hand_assignment_uses_body_wrists_not_detector_order_and_rejects_ambiguity(self):
        tracked = body()
        result, ambiguous = motion.assign_hands(tracked, [hand(0.7, 0.7, 2), hand(0.3, 0.7, -2)])
        self.assertFalse(ambiguous)
        self.assertEqual(result["left"][0][:3], [0.3, 0.7, 0.1])
        self.assertEqual(result["right"][0][:3], [0.7, 0.7, 0.1])
        self.assertLessEqual(result["left"][0][3], 0.6)
        tracked["left_wrist"] = tracked["right_wrist"] = [0.5, 0.7, 0.1, 0.95]
        result, ambiguous = motion.assign_hands(tracked, [hand(0.5, 0.7)])
        self.assertTrue(ambiguous)
        self.assertEqual(result, {"left": None, "right": None})

    def test_short_missing_motion_is_marked_interpolated_but_long_hand_gaps_stay_unknown(self):
        raw = frames()
        for index in range(len(raw)):
            raw[index]["hands"]["left"] = [[0.3, 0.7, 0, 0.6] for _ in range(21)]
        for index in (20, 21):
            raw[index]["body"].pop("left_wrist")
            raw[index]["hands"]["left"] = None
        for index in range(60, 66):
            raw[index]["hands"]["left"] = None
        result = motion.finalize_motion(raw, source_fps=30)
        self.assertEqual(result["quality"]["body"]["left_wrist"]["interpolated_frames"], 2)
        self.assertLessEqual(result["frames"][20]["body"]["left_wrist"][3], 0.3)
        self.assertEqual(result["quality"]["hands"]["left"]["longest_gap_frames"], 6)
        self.assertIsNone(result["frames"][62]["hands"]["left"])
        self.assertEqual(result["quality"]["hands"]["left"]["observed_missing_frame_ranges"], [[20, 21], [60, 65]])
        self.assertEqual(result["quality"]["hands"]["left"]["missing_frame_ranges"], [[60, 65]])
        self.assertTrue(result["quality"]["hand_missing_warning"])
        self.assertFalse(result["quality"]["lower_body_observed"])
        self.assertNotIn("left_ankle", result["frames"][0]["body"])
        self.assertNotIn("left_ankle", raw[0]["body"])

    def test_body_gate_uses_observed_data_and_does_not_treat_interpolation_as_evidence(self):
        raw = frames()
        for index in range(0, len(raw), 2):
            raw[index]["body"].pop("right_wrist")
        with self.assertRaises(motion.ExtractionError) as caught:
            motion.finalize_motion(raw, source_fps=30)
        self.assertEqual(caught.exception.reason, "body_tracking_insufficient")
        self.assertEqual(caught.exception.quality["body"]["right_wrist"]["coverage"], 0.5)
        self.assertGreater(caught.exception.quality["body"]["right_wrist"]["interpolated_frames"], 0)

    def test_pose_output_has_no_face_landmarks_or_source_appearance(self):
        landmarks = [point(0.5, 0.5) for _ in range(33)]
        landmarks[7], landmarks[8] = point(0.4, 0.2), point(0.6, 0.2)
        result = motion.body_from_pose(landmarks)
        self.assertEqual(set(result), set(motion.BODY_JOINTS))
        self.assertEqual(result["head_center"][:2], [0.5, 0.2])
        self.assertFalse(any(name in result for name in ("nose", "eyes", "face", "mouth")))

    def test_missing_hand_crop_maps_to_screen_and_recovers_only_the_missing_side(self):
        tracked = body()
        assigned = {"left": None, "right": [[0.7, 0.7, 0.1, 0.6] for _ in range(21)]}
        bounds = motion.hand_crop_bounds(tracked, "left")
        x0, y0, x1, y1 = bounds
        crop_points = [point((0.3 * motion.WIDTH - x0) / (x1 - x0) + index * .001,
                             (0.7 * motion.HEIGHT - y0) / (y1 - y0) - index * .001,
                             index * .001) for index in range(21)]
        class Pixels:
            def __getitem__(self, slices): return self
        calls = []
        detector = SimpleNamespace(detect=lambda image: calls.append(image) or SimpleNamespace(hand_landmarks=[crop_points]))
        cv2 = SimpleNamespace(resize=lambda image, size, interpolation: image, INTER_CUBIC=1)
        mp = SimpleNamespace(Image=lambda **kwargs: kwargs, ImageFormat=SimpleNamespace(SRGB=1))
        statistics = {"attempts": {"left": 0, "right": 0}, "recovered_frames": {"left": 0, "right": 0},
                      "ambiguous_results": {"left": 0, "right": 0}}
        result = motion.recover_crop_hands(tracked, assigned, Pixels(), detector, cv2, mp, statistics)
        self.assertEqual(len(calls), 1)
        self.assertEqual(statistics["attempts"], {"left": 1, "right": 0})
        self.assertEqual(statistics["recovered_frames"], {"left": 1, "right": 0})
        self.assertEqual(result["right"], assigned["right"])
        self.assertAlmostEqual(result["left"][0][0], .3)
        self.assertAlmostEqual(result["left"][0][1], .7)
        self.assertAlmostEqual(result["left"][0][2], .1)
        self.assertAlmostEqual(result["left"][20][2], .1 + .02 * (x1 - x0) / motion.WIDTH)
        self.assertLessEqual(result["left"][0][3], .5)

    def test_crop_does_not_turn_no_detection_or_out_of_crop_points_into_fingers(self):
        tracked = body()
        class Pixels:
            def __getitem__(self, slices): return self
        statistics = {"attempts": {"left": 0, "right": 0}, "recovered_frames": {"left": 0, "right": 0},
                      "ambiguous_results": {"left": 0, "right": 0}}
        cv2 = SimpleNamespace(resize=lambda image, size, interpolation: image, INTER_CUBIC=1)
        mp = SimpleNamespace(Image=lambda **kwargs: kwargs, ImageFormat=SimpleNamespace(SRGB=1))
        detector = SimpleNamespace(detect=lambda image: SimpleNamespace(hand_landmarks=[]))
        result = motion.recover_crop_hands(tracked, {"left": None, "right": None}, Pixels(), detector, cv2, mp, statistics)
        self.assertEqual(result, {"left": None, "right": None})
        self.assertEqual(statistics["attempts"], {"left": 1, "right": 1})
        self.assertEqual(statistics["recovered_frames"], {"left": 0, "right": 0})
        outside = hand(.5, .5)
        outside[-1].x = 1.1
        self.assertEqual(motion.map_crop_hands([outside], (0, 0, 288, 288)), [])

    def test_cpu_video_pipeline_processes_all_144_timestamps_without_live_dependencies(self):
        timestamps = {"body": [], "hands": []}
        landmarks = [point(0.5, 0.5) for _ in range(33)]
        for name, index in motion.BODY_INDICES.items():
            if name in body():
                p = body()[name]
                landmarks[index] = point(*p[:3])
            else:
                landmarks[index] = point(0.5, 0.9, confidence=0.1)
        class Task:
            def __init__(self, name): self.name = name
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def detect_for_video(self, image, timestamp):
                timestamps[self.name].append(timestamp)
                return SimpleNamespace(pose_landmarks=[landmarks]) if self.name == "body" else SimpleNamespace(hand_landmarks=[])
            def detect(self, image): return SimpleNamespace(hand_landmarks=[])
        delegates = []
        class BaseOptions:
            Delegate = SimpleNamespace(CPU="CPU")
            def __init__(self, **kwargs): delegates.append(kwargs["delegate"])
        class Capture:
            def __init__(self, path): self.reads, self.released = 0, False
            def isOpened(self): return True
            def get(self, key): return 30.0
            def read(self):
                self.reads += 1
                return True, SimpleNamespace(shape=(1024, 576, 3))
            def release(self): self.released = True
        capture = Capture(None)
        class Pixels:
            def __getitem__(self, slices): return self
        cv2 = SimpleNamespace(VideoCapture=lambda path: capture, CAP_PROP_FPS=1,
            COLOR_BGR2RGB=2, cvtColor=lambda frame, code: Pixels(), INTER_CUBIC=3,
            resize=lambda frame, size, interpolation: frame)
        vision = SimpleNamespace(RunningMode=SimpleNamespace(VIDEO="VIDEO", IMAGE="IMAGE"),
            PoseLandmarkerOptions=lambda **kwargs: kwargs, HandLandmarkerOptions=lambda **kwargs: kwargs,
            PoseLandmarker=SimpleNamespace(create_from_options=lambda options: Task("body")),
            HandLandmarker=SimpleNamespace(create_from_options=lambda options: Task("hands")))
        mp = SimpleNamespace(tasks=SimpleNamespace(vision=vision, BaseOptions=BaseOptions),
            Image=lambda **kwargs: kwargs, ImageFormat=SimpleNamespace(SRGB=1))
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "private.mp4"
            source.write_bytes(b"\x00\x00\x00\x20ftyp" + b"x" * 24)
            model_paths = {name: Path(directory) / name for name in motion.MODEL_URLS}
            with patch.dict("sys.modules", {"cv2": cv2, "mediapipe": mp}), patch.object(motion, "ensure_models", return_value=model_paths):
                result = motion.extract_motion(source, directory)
            output = Path(directory) / "motion.json"
            motion.write_motion(output, result)
            document = output.read_text()
            self.assertNotIn("PRIVATE_PIXELS", document)
            self.assertNotIn(str(source), document)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertTrue(capture.released)
        self.assertEqual(delegates, ["CPU", "CPU", "CPU"])
        self.assertEqual(len(result["frames"]), 144)
        self.assertEqual(timestamps["body"], timestamps["hands"])
        self.assertEqual(len(set(timestamps["body"])), 144)
        self.assertEqual(timestamps["body"][-1], 5958)
        self.assertTrue(result["quality"]["hand_missing_warning"])
        self.assertEqual(result["quality"]["hand_crop_fallback"]["attempts"], {"left": 144, "right": 144})

    def test_cli_failures_do_not_echo_private_paths_or_upstream_exception_content(self):
        output = io.StringIO()
        with redirect_stdout(output), patch.object(motion, "extract_motion", side_effect=RuntimeError("https://secret.example/signed?token=PRIVATE")):
            status = motion.main(["--input", "private.mp4", "--output", "motion.json", "--model-dir", "models"])
        self.assertEqual(status, 1)
        self.assertEqual(json.loads(output.getvalue()), {"status": "stopped", "reason": "motion_extraction_failed"})
        self.assertNotIn("PRIVATE", output.getvalue())

    def test_window_reads_exact_source_frames_and_restarts_detector_clock(self):
        for start, fps in ((3, 30.), (6, 24.), (.125, 29.97), (3, 60.)):
            with self.subTest(start=start, fps=fps):
                result, stats = self._cpu_window_fixture(start_seconds=start, source_fps=fps)
                first = round(start * fps)
                expected = [first + round(index / 24 * fps) for index in range(144)]
                self.assertEqual(stats["samples"], expected)
                self.assertEqual(stats["timestamps"], [round(index * 1000 / 24) for index in range(144)])
                self.assertEqual(stats["captures"][0].index,
                                 max(expected[-1], first + math.ceil(6 * fps - 1e-9) - 1))
                self.assertTrue(stats["captures"][0].released)
                self.assertEqual(result["quality"]["source_start_frame"], first)
                self.assertEqual(result["quality"]["source_start_seconds"], round(first / fps, 6))
                self.assertEqual(result["quality"]["window_duration_seconds"], 6)
                self.assertEqual(len(result["frames"]), 144)

    def test_exact_final_six_seconds_pass_but_one_missing_source_frame_fails(self):
        result, stats = self._cpu_window_fixture(start_seconds=6, total_source_frames=360)
        self.assertEqual((stats["samples"][0], stats["samples"][-1]), (180, 359))
        self.assertEqual(result["quality"]["source_end_frame"], 359)
        with self.assertRaises(motion.ExtractionError) as caught:
            self._cpu_window_fixture(start_seconds=6, total_source_frames=359)
        self.assertEqual(caught.exception.reason, "source_video_too_short")
        self.assertEqual(caught.exception.quality["source_start_frame"], 180)
        self.assertEqual(caught.exception.quality["source_frame_index"], 358)
        self.assertTrue(self.window_statistics["captures"][0].released)

    def test_high_fps_tail_is_verified_even_after_all_144_samples_exist(self):
        with self.assertRaises(motion.ExtractionError) as caught:
            self._cpu_window_fixture(start_seconds=3, source_fps=60., total_source_frames=539)
        self.assertEqual(caught.exception.reason, "source_video_too_short")
        self.assertEqual(caught.exception.quality["sampled_frames"], 144)
        self.assertEqual(caught.exception.quality["source_frame_index"], 538)
        self.assertTrue(self.window_statistics["captures"][0].released)

    def test_real_quality_gate_selects_later_continuous_window_without_relaxing_it(self):
        result, stats = self._cpu_window_fixture(total_source_frames=360, weak_core_until=180, selector=True)
        self.assertEqual(result["quality"]["source_start_frame"], 180)
        self.assertEqual(result["quality"]["source_start_seconds"], 6)
        attempts = result["quality"]["window_search"]
        self.assertEqual([value["start_seconds"] for value in attempts], [0, 3, 6])
        self.assertEqual([value["quality"]["body"]["right_elbow"]["coverage"] for value in attempts], [0., .5, 1.])
        self.assertEqual([value["reason"] for value in attempts[:-1]], ["body_tracking_insufficient"] * 2)
        self.assertEqual(result["quality"]["minimum_core_coverage"], .75)
        self.assertEqual(result["quality"]["maximum_core_gap_frames"], 12)
        self.assertEqual(stats["samples"][-144:], [180 + round(index / 24 * 30) for index in range(144)])
        self.assertEqual(len(stats["captures"]), 3)
        self.assertTrue(all(capture.released for capture in stats["captures"]))

    def test_invalid_window_fails_before_input_models_or_decoder_access(self):
        with patch.object(motion, "ensure_models") as models:
            for start in (-1, float("nan"), float("inf"), True, "3", 601):
                with self.subTest(start=start), self.assertRaisesRegex(motion.ExtractionError, "invalid_start_seconds"):
                    motion.extract_motion("/missing/private.mp4", "/missing/models", start_seconds=start)
            models.assert_not_called()


if __name__ == "__main__":
    unittest.main()

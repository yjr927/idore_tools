"""Selection must never combine moments or replace a previously locked window."""
import copy
from pathlib import Path
import unittest
from unittest.mock import Mock

from scripts.extract_motion_pose import ExtractionError
from scripts.solo_motion_windows import MOTION_REVISION, WINDOW_STARTS, select_solo_window


def accepted(start=0):
    return {"duration": 6, "fps": 24, "frames": [{"observed_frame": index} for index in range(144)],
            "quality": {"source_start_seconds": start, "source_start_frame": round(start * 30),
                        "window_duration_seconds": 6, "body": {"right_elbow": {"coverage": 1.}}}}


class SoloMotionWindowTests(unittest.TestCase):
    def setUp(self):
        self.source, self.models = Path("/private/source.mp4"), Path("/private/models")

    def test_first_accepted_complete_window_is_unchanged_and_stops_search(self):
        value = accepted(3)
        original = copy.deepcopy(value)
        failed = {"body": {"right_elbow": {"coverage": .6, "longest_gap_frames": 20}}}
        extract = Mock(side_effect=[ExtractionError("body_tracking_insufficient", failed), value])
        result = select_solo_window(self.source, self.models, extractor=extract)
        self.assertIs(result, value)
        self.assertEqual(result["frames"], original["frames"])
        self.assertEqual([call.kwargs["start_seconds"] for call in extract.call_args_list], [0, 3])
        self.assertEqual(result["quality"]["source_start_frame"], 90)
        self.assertEqual(result["quality"]["motion_revision"], MOTION_REVISION)
        self.assertEqual(result["quality"]["window_search"], [
            {"start_seconds": 0, "reason": "body_tracking_insufficient", "quality": failed},
            {"start_seconds": 3, "status": "passed", "quality": original["quality"]}])
        self.assertNotIn("window_search", result["quality"]["window_search"][-1]["quality"])

    def test_locked_window_is_revalidated_once_without_trying_earlier_or_later_motion(self):
        extract = Mock(return_value=accepted(6))
        result = select_solo_window(self.source, self.models, extractor=extract, selected_start=6)
        extract.assert_called_once_with(self.source, self.models, start_seconds=6)
        self.assertEqual(result["quality"]["source_start_seconds"], 6)
        extract = Mock(side_effect=[ExtractionError("body_tracking_insufficient", {"coverage": .5}), accepted(9)])
        with self.assertRaises(ExtractionError) as caught:
            select_solo_window(self.source, self.models, extractor=extract, selected_start=6)
        self.assertEqual(caught.exception.reason, "solo_no_clear_window")
        self.assertEqual(caught.exception.quality["selected_start_seconds"], 6)
        extract.assert_called_once_with(self.source, self.models, start_seconds=6)

    def test_first_short_window_ends_search_and_keeps_quality_for_every_attempt(self):
        errors = [ExtractionError("body_tracking_insufficient", {"coverage": .5}),
                  ExtractionError("source_video_too_short", {"sampled_frames": 80})]
        extract = Mock(side_effect=errors + [accepted(6)])
        with self.assertRaises(ExtractionError) as caught:
            select_solo_window(self.source, self.models, extractor=extract)
        self.assertEqual(caught.exception.reason, "solo_no_clear_window")
        self.assertEqual([call.kwargs["start_seconds"] for call in extract.call_args_list], [0, 3])
        self.assertEqual([entry["quality"] for entry in caught.exception.quality["windows"]],
                         [error.quality for error in errors])

    def test_all_bad_windows_are_bounded_and_never_spliced_or_relaxed(self):
        extract = Mock(side_effect=[ExtractionError("body_tracking_insufficient", {"gap_frames": 20})
                                   for _ in WINDOW_STARTS])
        with self.assertRaises(ExtractionError) as caught:
            select_solo_window(self.source, self.models, extractor=extract)
        self.assertEqual([call.kwargs["start_seconds"] for call in extract.call_args_list], [0, 3, 6, 9, 12, 15, 18])
        self.assertEqual(caught.exception.reason, "solo_no_clear_window")
        self.assertEqual(len(caught.exception.quality["windows"]), 7)

    def test_nontracking_error_and_unexpected_exception_are_not_hidden_by_search(self):
        for error in (ExtractionError("unsupported_source_dimensions"), RuntimeError("decoder crashed")):
            extract = Mock(side_effect=[error, accepted(3)])
            with self.subTest(error=type(error).__name__), self.assertRaises(type(error)) as caught:
                select_solo_window(self.source, self.models, extractor=extract)
            self.assertIs(caught.exception, error)
            extract.assert_called_once_with(self.source, self.models, start_seconds=0)

    def test_invalid_locked_window_does_not_open_or_decode_a_source(self):
        extract = Mock()
        for start in (-1, True, "3", float("nan"), float("inf"), 601):
            with self.subTest(start=start), self.assertRaisesRegex(ExtractionError, "invalid_start_seconds"):
                select_solo_window(self.source, self.models, extractor=extract, selected_start=start)
        extract.assert_not_called()


if __name__ == "__main__":
    unittest.main()

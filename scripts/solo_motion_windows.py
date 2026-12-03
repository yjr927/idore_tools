"""Choose a complete observed solo window without weakening tracking gates."""
from copy import deepcopy

from scripts.extract_motion_pose import ExtractionError, _finite

MOTION_REVISION = "solo-observed-windows-v1"
WINDOW_STARTS = (0, 3, 6, 9, 12, 15, 18)


def select_solo_window(source, models, extractor=None, *, selected_start=None):
    """Return the first valid six seconds, or revalidate only a locked window.

    The caller owns the source SHA binding and persistence of the selected
    start. This function never changes a previously supplied selection.
    """
    from scripts.extract_motion_pose import extract_motion

    if selected_start is not None and (
            not _finite(selected_start) or not 0 <= selected_start <= 600):
        raise ExtractionError("invalid_start_seconds")
    extract = extractor or extract_motion
    attempts = []
    starts = WINDOW_STARTS if selected_start is None else (selected_start,)
    for start in starts:
        try:
            motion = extract(source, models, start_seconds=start)
        except ExtractionError as exc:
            attempts.append({"start_seconds": start, "reason": exc.reason,
                             "quality": deepcopy(exc.quality)})
            if exc.reason == "source_video_too_short":
                break
            if exc.reason != "body_tracking_insufficient":
                raise
        else:
            # Copy before attaching search metadata: no circular quality tree,
            # coordinates, source pixels, paths or signed URLs are added here.
            attempts.append({"start_seconds": start, "status": "passed",
                             "quality": deepcopy(motion["quality"])})
            motion["quality"]["window_search"] = attempts
            motion["quality"]["motion_revision"] = MOTION_REVISION
            return motion
    raise ExtractionError("solo_no_clear_window", {
        "windows": attempts, "motion_revision": MOTION_REVISION,
        "selected_start_seconds": selected_start})

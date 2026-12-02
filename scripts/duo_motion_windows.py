"""Find one fully observed six-second duet without relaxing tracking gates."""
from scripts.extract_motion_pose import ExtractionError

MOTION_REVISION = 'duo-observed-windows-v2'
WINDOW_STARTS = (0, 3, 6, 9, 12, 15, 18)
RETRYABLE = {'duo_performer_tracking_lost', 'body_tracking_insufficient'}


def select_duo_window(source, models, extractor=None):
    from scripts.extract_duo_motion_pose import extract_duo_motion
    extract = extractor or extract_duo_motion
    attempts = []
    for start in WINDOW_STARTS:
        try:
            motion = extract(source, models, start_seconds=start)
        except ExtractionError as exc:
            attempts.append({'start_seconds': start, 'reason': exc.reason, 'quality': exc.quality})
            if exc.reason == 'source_video_too_short':
                break
            if exc.reason not in RETRYABLE:
                # Identity ambiguity and extra people are not tracking gaps.
                raise
        else:
            motion['quality']['window_search'] = attempts + [{'start_seconds': start, 'status': 'passed'}]
            motion['quality']['motion_revision'] = MOTION_REVISION
            return motion
    raise ExtractionError('duo_no_clear_window', {'windows': attempts, 'motion_revision': MOTION_REVISION})

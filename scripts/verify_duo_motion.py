#!/usr/bin/env python3
"""Read-only, keyless tracking diagnosis for the one verified duo reference."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.duo_motion_windows import MOTION_REVISION, select_duo_window
from scripts.extract_motion_pose import BODY_JOINTS, ExtractionError
from scripts.prepare_motion_source import PreflightStopped, download_reference
from scripts.render_duo_motion_clay import validate_duo_motion
from scripts.resolve_tiktok_reference import TikTokReferenceError, resolve_tiktok_reference

SOURCE_URL = 'https://www.tiktok.com/@vinniebam0/video/7712632646970494222'
SOURCE_ID = '7712632646970494222'
SOURCE_AUTHOR = 'vinniebam0'
SAFE_STRINGS = set(BODY_JOINTS) | {'left_start', 'right_start', 'left', 'right', 'passed', MOTION_REVISION,
    'initial_screen_left_right_then_global_temporal_continuity',
    'global_unique_assignment_across_four_body_wrists', 'independent_monocular_estimates_not_shared_metric_3d'}
OMIT = object()


def safe_quality(value, depth=0, key=''):
    """Publish bounded numeric diagnostics, never frames, paths or upstream text."""
    if depth > 9:
        return OMIT
    if value is None or isinstance(value, bool):
        return value
    if type(value) in (int, float):
        return value if math.isfinite(value) and abs(value) <= 10 ** 9 else OMIT
    if isinstance(value, str):
        return value if value in SAFE_STRINGS or key == 'reason' and re.fullmatch(r'[a-z][a-z0-9_]{0,79}', value) else OMIT
    if isinstance(value, list):
        return [v for item in value[:144] if (v := safe_quality(item, depth + 1, key)) is not OMIT]
    if isinstance(value, dict):
        output = {}
        for name, item in list(value.items())[:80]:
            if (not isinstance(name, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', name)
                    or name in {'frames', 'image', 'pixels', 'url', 'path', 'token', 'key', 'authorization'}):
                continue
            cleaned = safe_quality(item, depth + 1, name)
            if cleaned is not OMIT:
                output[name] = cleaned
        return output
    return OMIT


def verify(*, resolver=None, downloader=None, selector=None):
    try:
        reference = (resolver or resolve_tiktok_reference)(SOURCE_URL)
        if (str(reference.video_id) != SOURCE_ID or not isinstance(reference.author, str)
                or reference.author.casefold() != SOURCE_AUTHOR):
            raise PreflightStopped('source_identity_mismatch')
        with tempfile.TemporaryDirectory(prefix='idore-duo-diagnostic-') as temporary:
            scratch = Path(temporary)
            original = scratch / 'private-original.mp4'
            result = (downloader or download_reference)(reference.url, original)
            if not isinstance(result, dict) or result.get('verified') is not True:
                raise PreflightStopped('reference_download_not_verified')
            motion = (selector or select_duo_window)(original, scratch / 'models')
            try:
                validate_duo_motion(motion)
            except (ValueError, TypeError, KeyError):
                raise ExtractionError('duo_quality_validation_failed') from None
            quality = dict(motion['quality'], tracks=[{'track_id': track['track_id'], 'quality': track['quality']}
                                                     for track in motion['tracks']])
            return {'status': 'passed', 'quality': safe_quality(quality)}
    except (ExtractionError, PreflightStopped, TikTokReferenceError) as exc:
        reason = getattr(exc, 'reason', None) or getattr(exc, 'code', None)
        if not isinstance(reason, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,79}', reason):
            reason = 'duo_verification_failed'
        quality = safe_quality(getattr(exc, 'quality', None))
        return {'status': 'stopped', 'reason': reason, 'quality': None if quality is OMIT else quality}
    except Exception:
        return {'status': 'stopped', 'reason': 'duo_verification_failed', 'quality': None}


@contextmanager
def quiet_runtime():
    # MediaPipe/OpenCV may write directly to native stderr. Only the final safe
    # JSON is useful in this diagnostic; no source bytes or URLs enter the log.
    saved = [os.dup(1), os.dup(2)]
    try:
        with open(os.devnull, 'w') as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
            with redirect_stdout(sink), redirect_stderr(sink):
                yield
    finally:
        for target, descriptor in zip((1, 2), saved):
            os.dup2(descriptor, target)
            os.close(descriptor)


def main(argv=None):
    if (sys.argv[1:] if argv is None else argv) or os.environ.get('GITHUB_ACTIONS') != 'true':
        summary = {'status': 'stopped', 'reason': 'fixed_github_diagnostic_required', 'quality': None}
    else:
        with quiet_runtime():
            summary = verify()
    print(json.dumps(summary, ensure_ascii=False, allow_nan=False), flush=True)
    return 0 if summary['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())

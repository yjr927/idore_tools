#!/usr/bin/env python3
"""Keyless, fixed-source pose-count comparison; never produces motion or media.

The 28 source frames are identical across four modes. Each VIDEO context starts
fresh at its window, as in production. A completed comparison is NOT approval of
six-second tracking, performer identities, a white model, or a generated film.
"""
from contextlib import ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.request import Request, build_opener
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.duo_motion_windows import WINDOW_STARTS
from scripts.extract_duo_motion_pose import center
from scripts.extract_motion_pose import (CORE_JOINTS, FPS, HEIGHT, WIDTH, MAX_MODEL_BYTES,
    ExtractionError, _NoRedirect, body_from_pose)
from scripts.prepare_motion_source import PreflightStopped, download_reference
from scripts.resolve_tiktok_reference import resolve_tiktok_reference
from scripts.verify_duo_motion import SOURCE_AUTHOR, SOURCE_ID, SOURCE_URL, quiet_runtime

SAMPLES_PER_WINDOW = 4
VARIANTS = (('full', 'video'), ('full', 'image'), ('heavy', 'video'), ('heavy', 'image'))
MODEL_URLS = {name: 'https://storage.googleapis.com/mediapipe-models/pose_landmarker/'
    f'pose_landmarker_{name}/float16/1/pose_landmarker_{name}.task' for name in ('full', 'heavy')}


def download_models(directory):
    """Only fixed version-1 Google assets, bounded bytes, no auth or redirects."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    paths, fingerprints = {}, {}
    for name, url in MODEL_URLS.items():
        target = directory / f'pose_landmarker_{name}.task'
        try:
            request = Request(url, headers={'User-Agent': 'idore-pose-diagnostic/1.0'})
            with build_opener(_NoRedirect).open(request, timeout=30) as response:
                if response.status != 200 or response.geturl() != url:
                    raise ExtractionError('model_download_rejected')
                size, digest = 0, hashlib.sha256()
                with target.open('wb') as output:
                    while True:
                        chunk = response.read(min(1024 * 1024, MAX_MODEL_BYTES + 1 - size))
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > MAX_MODEL_BYTES:
                            raise ExtractionError('model_download_too_large')
                        output.write(chunk)
                        digest.update(chunk)
                if size < 1024:
                    raise ExtractionError('invalid_model_download')
            # The official task bundle must contain both networks. Hashes identify
            # the observed public model; they are not claimed as a pinned digest.
            with zipfile.ZipFile(target) as bundle:
                if not {'pose_detector.tflite', 'pose_landmarks_detector.tflite'} <= set(bundle.namelist()):
                    raise ExtractionError('invalid_model_download')
            fingerprints[name] = {'sha256': digest.hexdigest(), 'bytes': size}
            paths[name] = target
        except ExtractionError:
            raise
        except Exception:
            raise ExtractionError('model_download_failed') from None
    return paths, fingerprints


def read_samples(source, cv2):
    """Decode sequentially, retain only 28 resized frames in private memory."""
    source = Path(source)
    if not source.is_file() or not 28 <= source.stat().st_size <= 200_000_000:
        raise ExtractionError('invalid_local_input')
    with source.open('rb') as handle:
        if handle.read(8)[4:8] != b'ftyp':
            raise ExtractionError('input_must_be_local_mp4')
    capture = cv2.VideoCapture(str(source))
    try:
        if not capture.isOpened():
            raise ExtractionError('local_video_decode_failed')
        source_fps = capture.get(cv2.CAP_PROP_FPS)
        if not isinstance(source_fps, (int, float)) or not math.isfinite(source_fps) or not 1 <= source_fps <= 240:
            raise ExtractionError('unsupported_source_fps')
        windows, source_index, frame = [], -1, None
        for start in WINDOW_STARTS:
            samples = []
            for index in range(SAMPLES_PER_WINDOW):
                wanted = round(start * source_fps) + round(index / FPS * source_fps)
                while source_index < wanted:
                    success, frame = capture.read()
                    if not success:
                        raise ExtractionError('source_video_too_short')
                    source_index += 1
                if frame is None or len(frame.shape) != 3:
                    raise ExtractionError('local_video_decode_failed')
                height, width = frame.shape[:2]
                if min(width, height) < 200 or abs(width / height - WIDTH / HEIGHT) > .02:
                    raise ExtractionError('unsupported_source_dimensions')
                resized = frame if (width, height) == (WIDTH, HEIGHT) else cv2.resize(
                    frame, (WIDTH, HEIGHT), interpolation=cv2.INTER_AREA)
                rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
                samples.append((wanted, round(index * 1000 / FPS), rgb))
            windows.append((start, samples))
        return float(source_fps), windows
    finally:
        capture.release()


def pose_counts(result):
    detected = list(result.pose_landmarks)
    if len(detected) > 3:
        raise ExtractionError('unexpected_pose_result')
    bodies = [body_from_pose(pose) for pose in detected]
    core = [sum(joint in body for joint in CORE_JOINTS) for body in bodies]
    shoulders = [center(body) is not None for body in bodies]
    return {'detected_pose_count': len(detected),
            'usable_body_count': sum(both and count >= 4 for both, count in zip(shoulders, core)),
            'core_joint_counts': core, 'both_shoulders_present': shoulders}


def compare_source(source, model_paths):
    try:
        import cv2
        import mediapipe as mp
    except ImportError:
        raise ExtractionError('required_cpu_dependencies_missing') from None
    source_fps, windows = read_samples(source, cv2)
    vision, base = mp.tasks.vision, mp.tasks.BaseOptions
    observations = []
    for start, samples in windows:
        counts = {}
        # Fresh VIDEO state at every start reproduces production's early failure.
        with ExitStack() as contexts:
            detectors = {}
            for model, mode in VARIANTS:
                options = vision.PoseLandmarkerOptions(base_options=base(
                    model_asset_path=str(model_paths[model]), delegate=base.Delegate.CPU),
                    running_mode=getattr(vision.RunningMode, mode.upper()), num_poses=3,
                    min_pose_detection_confidence=.5, min_pose_presence_confidence=.5,
                    min_tracking_confidence=.5, output_segmentation_masks=False)
                key = model + '_' + mode
                detectors[key] = contexts.enter_context(vision.PoseLandmarker.create_from_options(options))
                counts[key] = []
            for source_frame, timestamp, rgb in samples:
                image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
                for model, mode in VARIANTS:
                    key = model + '_' + mode
                    detector = detectors[key]
                    result = detector.detect_for_video(image, timestamp) if mode == 'video' else detector.detect(image)
                    counts[key].append({'source_frame_index': source_frame, 'timestamp_ms': timestamp,
                                        **pose_counts(result)})
        observations.append({'start_seconds': start, 'variants': counts})
    return {'source_fps': source_fps, 'windows': observations,
            'samples_per_variant': len(windows) * SAMPLES_PER_WINDOW,
            'variant_count': len(VARIANTS), 'num_poses': 3,
            'detection_confidence': .5, 'presence_confidence': .5, 'tracking_confidence': .5,
            'width': WIDTH, 'height': HEIGHT, 'tracking_quality_verified': False}


def diagnose(*, resolver=None, downloader=None, models=None, comparator=None):
    try:
        reference = (resolver or resolve_tiktok_reference)(SOURCE_URL)
        if (str(reference.video_id) != SOURCE_ID or not isinstance(reference.author, str)
                or reference.author.casefold() != SOURCE_AUTHOR):
            raise PreflightStopped('source_identity_mismatch')
        with tempfile.TemporaryDirectory(prefix='idore-pose-comparison-') as temporary:
            scratch = Path(temporary)
            source = scratch / 'private-original.mp4'
            result = (downloader or download_reference)(reference.url, source)
            if not isinstance(result, dict) or result.get('verified') is not True:
                raise PreflightStopped('reference_download_not_verified')
            paths, fingerprints = (models or download_models)(scratch / 'models')
            comparison = (comparator or compare_source)(source, paths)
            return {'status': 'diagnostic_completed', 'models': fingerprints, 'comparison': comparison}
    except Exception as exc:
        reason = getattr(exc, 'reason', None) or getattr(exc, 'code', None)
        if not isinstance(reason, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,79}', reason):
            reason = 'pose_comparison_failed'
        return {'status': 'stopped', 'reason': reason}


def main(argv=None):
    if (sys.argv[1:] if argv is None else argv) or os.environ.get('GITHUB_ACTIONS') != 'true':
        summary = {'status': 'stopped', 'reason': 'fixed_github_diagnostic_required'}
    else:
        with quiet_runtime():
            summary = diagnose()
    print(json.dumps(summary, ensure_ascii=False, allow_nan=False), flush=True)
    return 0 if summary['status'] == 'diagnostic_completed' else 1


if __name__ == '__main__':
    raise SystemExit(main())

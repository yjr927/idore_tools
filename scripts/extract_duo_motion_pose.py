#!/usr/bin/env python3
"""Extract two independently observed dancers, with stable initial-side IDs.

MediaPipe Tasks supports multiple poses; its result list is not an identity ID.
We assign two trajectories globally using predicted shoulder centers and joint
continuity. Ambiguous identity or a prolonged missing dancer stops extraction.
Only measured joints are exported, never source pixels, faces, or audio.
"""
from __future__ import annotations

import argparse
import copy
import itertools
import json
import math
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.extract_motion_pose import (BODY_JOINTS, CORE_JOINTS, DURATION, FPS,
    FRAME_COUNT, HEIGHT, WIDTH, ExtractionError, _distance, _finite, _point,
    body_from_pose, ensure_models, finalize_motion, write_motion)

TRACK_IDS = ('left_start', 'right_start')
MAX_IDENTITY_GAP = 3
MIN_IDENTITY_MARGIN = .015


def center(body):
    shoulders = [body.get(side + '_shoulder') for side in ('left', 'right')]
    if not all(shoulders):
        return None
    return [sum(p[axis] for p in shoulders) / 2 for axis in range(3)]


class DuoTracker:
    """Continuity IDs never change when dancers exchange horizontal positions."""
    def __init__(self):
        self.previous = None
        self.velocity = [[0., 0., 0.], [0., 0., 0.]]
        self.last_index = None
        self.gap = 0
        self.missing_frames = []
        self.ambiguous_frames = []
        self.initial_frame = None
        self.last_diagnostics = {}

    def diagnostics(self):
        """Bounded numerical quality metadata; never pixels, URLs or faces."""
        return {**self.last_diagnostics, 'initial_assignment_frame': self.initial_frame,
                'last_assigned_frame': self.last_index, 'consecutive_missing_frames': self.gap,
                'missing_frames': list(self.missing_frames[-FRAME_COUNT:]),
                'ambiguous_frames': list(self.ambiguous_frames[-FRAME_COUNT:]),
                'identity_switches_allowed': False}

    def _missing(self, index, reason):
        self.gap += 1
        self.missing_frames.append(index)
        if reason == 'duo_identity_ambiguous':
            self.ambiguous_frames.append(index)
        if reason in ('duo_identity_ambiguous', 'duo_initial_sides_ambiguous') or self.gap > MAX_IDENTITY_GAP:
            raise ExtractionError(reason, self.diagnostics())
        return None

    def step(self, detected, index):
        detected = list(detected)
        bodies = [body for body in detected if center(body) is not None
                  and sum(name in body for name in CORE_JOINTS) >= 4]
        self.last_diagnostics = {'frame_index': index, 'detected_pose_count': len(detected),
            'usable_body_count': len(bodies),
            'core_joint_counts': [sum(name in body for name in CORE_JOINTS) for body in detected[:3]],
            'both_shoulders_present': [center(body) is not None for body in detected[:3]]}
        if len(detected) > 2:
            raise ExtractionError('duo_extra_performer_detected', self.diagnostics())
        if len(bodies) != 2:
            self.last_diagnostics['failure_stage'] = 'usable_body_count'
            return self._missing(index, 'duo_performer_tracking_lost')
        centers = [center(body) for body in bodies]
        if _distance(*centers) < .025:
            return self._missing(index, 'duo_identity_ambiguous')
        if self.previous is None:
            if abs(centers[0][0] - centers[1][0]) < .07:
                return self._missing(index, 'duo_initial_sides_ambiguous')
            ordered = sorted(bodies, key=lambda body: center(body)[0])
            self.initial_frame = index
        else:
            elapsed = index - self.last_index
            predictions = [[p + v * elapsed for p, v in zip(center(body), velocity)]
                           for body, velocity in zip(self.previous, self.velocity)]
            choices = []
            for order in ((0, 1), (1, 0)):
                cost, valid = 0., True
                for track, candidate in enumerate(order):
                    distance = _distance(predictions[track], centers[candidate])
                    if distance > .12:
                        valid = False
                        break
                    old_center, new_center = center(self.previous[track]), centers[candidate]
                    common = [name for name in CORE_JOINTS if name in self.previous[track] and name in bodies[candidate]]
                    shape = sum(_distance(
                        [self.previous[track][name][axis] - old_center[axis] for axis in range(3)],
                        [bodies[candidate][name][axis] - new_center[axis] for axis in range(3)])
                        for name in common) / max(1, len(common))
                    cost += distance + .3 * shape
                if valid:
                    choices.append((cost, order))
            choices.sort()
            if not choices:
                self.last_diagnostics['failure_stage'] = 'association_distance'
                return self._missing(index, 'duo_performer_tracking_lost')
            if len(choices) > 1 and choices[1][0] - choices[0][0] < MIN_IDENTITY_MARGIN:
                return self._missing(index, 'duo_identity_ambiguous')
            # A velocity prediction alone cannot prove that two similar dancers
            # crossed rather than approached and reversed. Disagreement with
            # measured positional continuity must stop, never silently swap IDs.
            positional = sorted((sum(_distance(center(self.previous[track]), centers[candidate])
                                     for track, candidate in enumerate(order)), order)
                                for order in ((0, 1), (1, 0)))
            if (positional[0][1] != choices[0][1]
                    or positional[1][0] - positional[0][0] < .005):
                return self._missing(index, 'duo_identity_ambiguous')
            ordered = [bodies[i] for i in choices[0][1]]
            self.velocity = [[(b - a) / elapsed for a, b in zip(center(old), center(new))]
                             for old, new in zip(self.previous, ordered)]
        self.previous = copy.deepcopy(ordered)
        self.last_index, self.gap = index, 0
        return ordered


def assign_duo_hands(bodies, detected_hands, max_distance=.10):
    """Assign each measured hand at most once across all four body wrists."""
    output = [{'left': None, 'right': None} for _ in TRACK_IDS]
    candidates = []
    for landmarks in list(detected_hands or [])[:4]:
        if len(landmarks) != 21:
            continue
        points = [_point(p, .6) for p in landmarks]
        if all(p is not None for p in points):
            candidates.append(points)
    wrists = [(track, side, body[side + '_wrist']) for track, body in enumerate(bodies)
              for side in ('left', 'right') if body.get(side + '_wrist') is not None]
    options = []
    for count in range(1, min(len(candidates), len(wrists)) + 1):
        for chosen in itertools.combinations(range(len(wrists)), count):
            for permutation in itertools.permutations(range(len(candidates)), count):
                pairs = list(zip(chosen, permutation))
                distances = [_distance(wrists[w][2], candidates[h][0]) for w, h in pairs]
                if all(d <= max_distance for d in distances):
                    options.append((count, sum(distances), pairs))
    options.sort(key=lambda item: (-item[0], item[1]))
    if not options:
        return output, False
    if len(options) > 1 and options[0][0] == options[1][0] and options[1][1] - options[0][1] < .015:
        return output, True
    for wrist_index, hand_index in options[0][2]:
        track, side, wrist = wrists[wrist_index]
        points = candidates[hand_index]
        output[track][side] = [[p[0], p[1], p[2] - points[0][2] + wrist[2], min(.6, wrist[3])]
                               for p in points]
    return output, False


def observed_motion_evidence(frames):
    """Reject frozen detections; interpolated low-confidence points are not evidence."""
    names = [('body', name) for name in CORE_JOINTS]
    names += [('hand', (side, joint)) for side in ('left', 'right') for joint in range(21)]
    best = None
    for kind, name in names:
        values = []
        for index, frame in enumerate(frames):
            if kind == 'body':
                value = frame.get('body', {}).get(name)
            else:
                side, joint = name
                hand = frame.get('hands', {}).get(side)
                value = hand[joint] if isinstance(hand, list) and len(hand) == 21 else None
            if isinstance(value, list) and len(value) == 4 and value[3] >= .35:
                values.append((index, value))
        if len(values) < 12:
            continue
        xs, ys = [p[0] for _, p in values], [p[1] for _, p in values]
        extent = math.hypot((max(xs) - min(xs)) * WIDTH / HEIGHT, max(ys) - min(ys))
        changes = sum(j == i + 1 and _distance(a, b) >= .0001
                      for (i, a), (j, b) in zip(values, values[1:]))
        if extent >= .005 and changes >= 6 and (best is None or extent > best['screen_range']):
            best = {'joint': str(name), 'screen_range': round(extent, 6), 'changed_observed_frames': changes}
    return best


def finalize_duo_motion(raw_tracks, tracker, *, source_fps, ambiguous_hand_frames=0):
    if len(raw_tracks) != 2 or tracker.initial_frame is None:
        raise ExtractionError('duo_requires_two_observed_tracks')
    if tracker.ambiguous_frames:
        raise ExtractionError('duo_identity_ambiguous')
    tracks = []
    for ident, raw in zip(TRACK_IDS, raw_tracks):
        result = finalize_motion(raw, source_fps=source_fps, ambiguous_hand_frames=ambiguous_hand_frames)
        evidence = observed_motion_evidence(result['frames'])
        if evidence is None:
            raise ExtractionError('duo_performer_motion_missing')
        result['quality']['motion_evidence'] = evidence
        tracks.append({'track_id': ident, 'initial_screen_side': ident.split('_')[0],
                       'frames': result['frames'], 'quality': result['quality']})
    # A single trajectory duplicated into two IDs is not a duo motion source.
    if tracks[0]['frames'] == tracks[1]['frames']:
        raise ExtractionError('duo_duplicate_motion_tracks')
    return {'schema_version': 2, 'cast_type': 'group', 'performer_count': 2,
        'fps': FPS, 'duration': DURATION, 'width': WIDTH, 'height': HEIGHT, 'tracks': tracks,
        'quality': {'source_pixels_used': False, 'identity_switches_allowed': False,
            'track_ids': list(TRACK_IDS), 'initial_assignment_frame': tracker.initial_frame,
            'assignment': 'initial_screen_left_right_then_global_temporal_continuity',
            'missing_identity_frames': list(tracker.missing_frames),
            'ambiguous_identity_frames': list(tracker.ambiguous_frames),
            'maximum_identity_gap_frames': MAX_IDENTITY_GAP,
            'hand_missing_warning': any(t['quality']['hand_missing_warning'] for t in tracks),
            'hand_assignment': 'global_unique_assignment_across_four_body_wrists',
            'depth': 'independent_monocular_estimates_not_shared_metric_3d'}}


def extract_duo_motion(input_path, model_dir, start_seconds=0):
    # Internal callers choose a bounded continuous source window. Never pad,
    # splice separate moments or use approximate keyframe seeking to fill it.
    if not _finite(start_seconds) or not 0 <= start_seconds <= 600:
        raise ExtractionError('invalid_start_seconds')
    source = Path(input_path)
    if not source.is_file() or not 28 <= source.stat().st_size <= 200_000_000:
        raise ExtractionError('invalid_local_input')
    with source.open('rb') as handle:
        if handle.read(8)[4:8] != b'ftyp':
            raise ExtractionError('input_must_be_local_mp4')
    try:
        import cv2
        import mediapipe as mp
    except ImportError:
        raise ExtractionError('required_cpu_dependencies_missing') from None
    models = ensure_models(model_dir)
    capture = cv2.VideoCapture(str(source))
    tracker, source_fps, start_frame = None, None, None
    source_index, index = -1, None
    try:
        if not capture.isOpened():
            raise ExtractionError('local_video_decode_failed')
        source_fps = capture.get(cv2.CAP_PROP_FPS)
        if not _finite(source_fps) or not 1 <= source_fps <= 240:
            raise ExtractionError('unsupported_source_fps')
        start_frame = round(start_seconds * source_fps)
        vision, base = mp.tasks.vision, mp.tasks.BaseOptions
        pose_options = vision.PoseLandmarkerOptions(base_options=base(
            model_asset_path=str(models['pose_landmarker_full.task']), delegate=base.Delegate.CPU),
            running_mode=vision.RunningMode.IMAGE, num_poses=3,
            min_pose_detection_confidence=.5, min_pose_presence_confidence=.5,
            min_tracking_confidence=.5, output_segmentation_masks=False)
        # The third pose slot detects and rejects an extra performer; it is never exported.
        hand_options = vision.HandLandmarkerOptions(base_options=base(
            model_asset_path=str(models['hand_landmarker.task']), delegate=base.Delegate.CPU),
            running_mode=vision.RunningMode.VIDEO, num_hands=4,
            min_hand_detection_confidence=.5, min_hand_presence_confidence=.5, min_tracking_confidence=.5)
        tracker, raw, ambiguous_hands = DuoTracker(), [[], []], 0
        frame = None
        with vision.PoseLandmarker.create_from_options(pose_options) as pose, vision.HandLandmarker.create_from_options(hand_options) as hands:
            for index in range(FRAME_COUNT):
                wanted = start_frame + round(index / FPS * source_fps)
                while source_index < wanted:
                    success, frame = capture.read()
                    if not success:
                        raise ExtractionError('source_video_too_short')
                    source_index += 1
                if frame is None or len(frame.shape) != 3:
                    raise ExtractionError('local_video_decode_failed')
                height, width = frame.shape[:2]
                if width < 200 or height < 200 or abs(width / height - WIDTH / HEIGHT) > .02:
                    raise ExtractionError('unsupported_source_dimensions')
                if (width, height) != (WIDTH, HEIGHT):
                    frame = cv2.resize(frame, (WIDTH, HEIGHT), interpolation=cv2.INTER_AREA)
                image = mp.Image(image_format=mp.ImageFormat.SRGB, data=cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                timestamp = round(index * 1000 / FPS)
                # IMAGE observations avoid the measured VIDEO-mode missing poses
                # on the verified duet. DuoTracker still owns temporal identity;
                # no pose order, missed person or ambiguous crossing is accepted.
                observed = pose.detect(image)
                detected_hands = hands.detect_for_video(image, timestamp)
                ordered = tracker.step([body_from_pose(p) for p in observed.pose_landmarks], index)
                if ordered is None:
                    for track in raw:
                        track.append({'body': {}, 'hands': {'left': None, 'right': None}})
                    continue
                assigned, unsure = assign_duo_hands(ordered, detected_hands.hand_landmarks)
                ambiguous_hands += int(unsure)
                for track, body, hand in zip(raw, ordered, assigned):
                    track.append({'body': body, 'hands': hand})
        result = finalize_duo_motion(raw, tracker, source_fps=source_fps, ambiguous_hand_frames=ambiguous_hands)
        result['quality'].update(requested_start_seconds=float(start_seconds),
            source_start_seconds=round(start_frame / source_fps, 6), source_start_frame=start_frame,
            source_end_frame=source_index, window_duration_seconds=DURATION, pose_image_mode=True)
        return result
    except ExtractionError as exc:
        quality = dict(exc.quality) if isinstance(exc.quality, dict) else {}
        if tracker is not None:
            quality.update(tracker.diagnostics())
        quality.update(requested_start_seconds=float(start_seconds), window_duration_seconds=DURATION, pose_image_mode=True,
                       frame_index=index, source_frame_index=source_index)
        if start_frame is not None:
            quality.update(source_start_frame=start_frame, source_fps=float(source_fps),
                           source_start_seconds=round(start_frame / source_fps, 6))
        exc.quality = quality
        raise
    finally:
        capture.release()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--model-dir', required=True)
    parser.add_argument('--start-seconds', type=float, default=0)
    args = parser.parse_args(argv)
    try:
        if Path(args.input).resolve() == Path(args.output).resolve():
            raise ExtractionError('input_output_must_differ')
        motion = extract_duo_motion(args.input, args.model_dir, start_seconds=args.start_seconds)
        write_motion(args.output, motion)
        print(json.dumps({'status': 'completed', 'performer_count': 2, 'frames': FRAME_COUNT,
                          'fps': FPS, 'duration': DURATION, 'quality': motion['quality']}))
        return 0
    except ExtractionError as exc:
        print(json.dumps({'status': 'stopped', 'reason': exc.reason, 'quality': exc.quality}))
        return 1
    except Exception:
        print(json.dumps({'status': 'stopped', 'reason': 'duo_motion_extraction_failed'}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

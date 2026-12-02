#!/usr/bin/env python3
"""Render two independently tracked performers in one shared, text-free scene.

Blender --background --python scripts/render_duo_motion_clay.py -- \
  --input duo-motion.json --output-dir frames

Screen positions and relative spacing come from each track's measured joints.
No source pixels, textures, identity images, faces, text, audio or APIs are used.
"""
import argparse
import json
import math
from pathlib import Path
import statistics
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.render_motion_clay import CORE, THRESHOLD, point
from scripts.extract_motion_pose import BODY_JOINTS
from scripts.extract_duo_motion_pose import observed_motion_evidence

TRACK_IDS = ('left_start', 'right_start')
LIMBS = tuple((side + '_' + a, side + '_' + b) for side in ('left', 'right')
              for a, b in (('shoulder', 'elbow'), ('elbow', 'wrist'),
                           ('hip', 'knee'), ('knee', 'ankle')))
FINGER_LINKS = tuple((a, b) for ids in ((0, 1, 2, 3, 4), (0, 5, 6, 7, 8),
    (0, 9, 10, 11, 12), (0, 13, 14, 15, 16), (0, 17, 18, 19, 20))
    for a, b in zip(ids, ids[1:]))


def load_duo_motion(path):
    path = Path(path)
    if not 1 <= path.stat().st_size <= 16 * 1024 * 1024:
        raise ValueError('Duo motion size is unsupported.')
    data = json.loads(path.read_text(encoding='utf-8'))
    return validate_duo_motion(data)


def validate_duo_motion(data):
    """Recheck both measured tracks before rendering or paid generation."""
    if (not isinstance(data, dict) or data.get('schema_version') != 2
            or data.get('performer_count') != 2 or data.get('cast_type') != 'group'
            or [data.get(k) for k in ('fps', 'duration', 'width', 'height')] != [24, 6, 576, 1024]):
        raise ValueError('Expected two tracked performers, schema 2, 24 fps, 6 seconds, 576x1024.')
    tracks = data.get('tracks')
    if (not isinstance(tracks, list) or len(tracks) != 2 or not all(isinstance(t, dict) for t in tracks)
            or [t.get('track_id') for t in tracks] != list(TRACK_IDS)
            or [t.get('initial_screen_side') for t in tracks] != ['left', 'right']):
        raise ValueError('Stable initial-side performer IDs are required.')
    quality = data.get('quality')
    if (not isinstance(quality, dict) or quality.get('identity_switches_allowed') is not False
            or quality.get('source_pixels_used') is not False
            or quality.get('track_ids') != list(TRACK_IDS)
            or type(quality.get('initial_assignment_frame')) is not int
            or not 0 <= quality['initial_assignment_frame'] <= 3
            or quality.get('maximum_identity_gap_frames') != 3):
        raise ValueError('Duo tracking provenance is required.')
    missing_ids = quality.get('missing_identity_frames')
    ambiguous = quality.get('ambiguous_identity_frames')
    if (not isinstance(missing_ids, list) or not isinstance(ambiguous, list)
            or any(type(i) is not int or not 0 <= i < 144 for i in missing_ids + ambiguous)
            or missing_ids != sorted(set(missing_ids)) or ambiguous != sorted(set(ambiguous))
            or ambiguous
            or any(all(i + gap in missing_ids for gap in range(4)) for i in missing_ids)):
        raise ValueError('Duo identity gaps exceed the recoverable limit.')
    for track in tracks:
        observed_quality = track.get('quality')
        observed = observed_quality.get('body') if isinstance(observed_quality, dict) else None
        if not isinstance(observed, dict):
            raise ValueError('Measured per-person coverage is required.')
        for name in CORE:
            stats = observed.get(name) or {}
            if (not isinstance(stats, dict)
                    or type(stats.get('observed_frames')) is not int or not 108 <= stats['observed_frames'] <= 144
                    or type(stats.get('coverage')) not in (int, float) or not .75 <= stats['coverage'] <= 1
                    or type(stats.get('longest_gap_frames')) is not int or not 0 <= stats['longest_gap_frames'] <= 12):
                raise ValueError('Each performer must pass measured upper-body coverage checks.')
        frames = track.get('frames')
        if not isinstance(frames, list) or len(frames) != 144:
            raise ValueError('Each performer requires exactly 144 frames.')
        missing = {name: 0 for name in CORE}
        for index, frame in enumerate(frames):
            if not isinstance(frame, dict) or not isinstance(frame.get('body'), dict):
                raise ValueError('Each performer frame needs measured body joints.')
            if set(frame['body']) - set(BODY_JOINTS):
                raise ValueError('Only generic body joints and head midpoint are allowed.')
            stamp = frame.get('t')
            if type(stamp) not in (int, float) or not math.isfinite(stamp) or abs(stamp - index / 24) > .001:
                raise ValueError('Both performers must share the exact timeline.')
            for name, value in frame['body'].items():
                if value is not None and (not point(value) or not 0 <= value[0] <= 1 or not 0 <= value[1] <= 1):
                    raise ValueError('Invalid measured body coordinates.')
            for name in CORE:
                value = frame['body'].get(name)
                missing[name] += not (point(value) and value[3] >= THRESHOLD)
            hands = frame.get('hands')
            if not isinstance(hands, dict) or set(hands) != {'left', 'right'}:
                raise ValueError('Both hand slots must be present for each performer.')
            for hand in hands.values():
                if hand is not None and (not isinstance(hand, list) or len(hand) != 21
                        or not all(point(p) and 0 <= p[0] <= 1 and 0 <= p[1] <= 1 for p in hand)):
                    raise ValueError('A hand needs 21 measured points or null.')
        if any(count > 36 for count in missing.values()):
            raise ValueError('One performer lacks sufficient measured upper-body motion.')
        if observed_motion_evidence(frames) is None:
            raise ValueError('Each performer must have independently observed motion; frozen tracks are unsupported.')
    if tracks[0]['frames'] == tracks[1]['frames']:
        raise ValueError('A duplicated single-person track cannot be rendered as a duo.')
    return data


def screen_point(value):
    """Shared image plane; z remains a weak, per-person monocular estimate."""
    return (value[0] * 576 / 1024, value[2] * 576 / 1024 * .12, 1 - value[1])


def measured_frame(frame):
    return {name: screen_point(value) for name, value in frame['body'].items()
            if point(value) and value[3] >= THRESHOLD}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', required=True)
    parser.add_argument('--output-dir', default='duo-clay-frames')
    parser.add_argument('--frame-limit', type=int, default=144)
    parser.add_argument('--validate-only', action='store_true')
    args = parser.parse_args(argv)
    data = load_duo_motion(args.input)
    if not 1 <= args.frame_limit <= 144:
        raise ValueError('Frame limit must be 1..144.')
    summary = {'schema_version': 2, 'performer_count': 2, 'track_ids': list(TRACK_IDS),
        'fps': 24, 'duration': 6, 'width': 576, 'height': 1024, 'frames': args.frame_limit,
        'representation': 'two_independent_measured_joint_clay_proxies',
        'identity_mapping': 'initial_left_and_right_preserved_through_motion',
        'relative_screen_positions': 'shared_full_frame_coordinates_no_independent_recentering',
        'source_pixels_used': False, 'face_or_clothing_geometry': False,
        'subtitles': False, 'text_overlay': False, 'audio': False,
        'missing_joints': 'omitted_not_copied_from_partner',
        'depth': 'weak_independent_monocular_estimate_not_shared_metric_3d'}
    if args.validate_only:
        print(json.dumps(summary, indent=2))
        return 0
    import bpy
    from mathutils import Vector

    bpy.ops.object.select_all(action='SELECT')
    bpy.ops.object.delete(use_global=False)
    scene = bpy.context.scene
    scene.render.engine = 'BLENDER_WORKBENCH'
    scene.render.resolution_x, scene.render.resolution_y = 576, 1024
    scene.render.resolution_percentage = 100
    scene.render.fps = 24
    scene.render.image_settings.file_format = 'PNG'
    scene.render.image_settings.color_mode = 'RGB'
    scene.render.film_transparent = False
    scene.render.use_file_extension = True
    scene.display.render_aa = '8'
    scene.display.shading.light = 'STUDIO'
    scene.display.shading.color_type = 'MATERIAL'
    scene.display.shading.show_shadows = True
    scene.display.shading.show_cavity = True
    scene.display.shading.background_type = 'WORLD'
    scene.world.color = (.14, .16, .18)
    try:
        scene.view_settings.view_transform = 'Standard'
    except TypeError:
        pass
    camera_data = bpy.data.cameras.new('Fixed shared duo camera')
    camera = bpy.data.objects.new('Fixed shared duo camera', camera_data)
    scene.collection.objects.link(camera)
    camera.location = (.28125, -3, .5)
    camera.rotation_euler = (Vector((.28125, 0, .5)) - camera.location).to_track_quat('-Z', 'Y').to_euler()
    camera_data.type, camera_data.sensor_fit = 'ORTHO', 'HORIZONTAL'
    camera_data.ortho_scale = 576 / 1024 * 1.04
    scene.camera = camera

    materials, widths = {}, {}
    for track, color in zip(data['tracks'], ((.80, .81, .83), (.62, .65, .69))):
        ident = track['track_id']
        material = bpy.data.materials.new(ident + ' neutral clay')
        material.diffuse_color = (*color, 1)
        materials[ident] = material
        spans = []
        for frame in track['frames']:
            points = measured_frame(frame)
            if all(s + '_shoulder' in points for s in ('left', 'right')):
                spans.append((Vector(points['left_shoulder']) - Vector(points['right_shoulder'])).length)
        widths[ident] = max(.035, min(.20, statistics.median(spans)))
    cache = {}

    def shape(ident, name, kind='sphere'):
        key = ident + ':' + name
        if key not in cache:
            if kind == 'bone':
                bpy.ops.mesh.primitive_cylinder_add(vertices=10, radius=1, depth=1)
            else:
                bpy.ops.mesh.primitive_uv_sphere_add(segments=12, ring_count=8, radius=1)
            obj = bpy.context.object
            obj.name = key
            obj.data.materials.append(materials[ident])
            for polygon in obj.data.polygons:
                polygon.use_smooth = True
            cache[key] = obj
        obj = cache[key]
        obj.hide_render = False
        return obj

    def sphere(ident, name, position, radius):
        obj = shape(ident, name)
        obj.location, obj.scale = position, (radius,) * 3
        return obj

    def bone(ident, name, a, b, radius):
        delta = b - a
        if delta.length < 1e-6:
            return
        obj = shape(ident, name, 'bone')
        obj.location = (a + b) / 2
        obj.rotation_mode = 'QUATERNION'
        obj.rotation_quaternion = delta.to_track_quat('Z', 'Y')
        obj.scale = (radius, radius, delta.length)

    output = Path(args.output_dir)
    output.mkdir(parents=True, exist_ok=True)
    if any(output.glob('frame-*.png')):
        raise ValueError('Output already contains frames; use a fresh directory.')
    for index in range(args.frame_limit):
        for obj in cache.values():
            obj.hide_render = True
        for track in data['tracks']:
            ident, frame = track['track_id'], track['frames'][index]
            points = {name: Vector(p) for name, p in measured_frame(frame).items()}
            width = widths[ident]
            for name, position in points.items():
                sphere(ident, name, position, width * (.24 if name == 'head_center' else .085))
            for a, b in LIMBS:
                if a in points and b in points:
                    bone(ident, a + '-' + b, points[a], points[b], width * (.095 if 'hip' in a else .075))
            if all(side + '_shoulder' in points for side in ('left', 'right')):
                shoulders = (points['left_shoulder'] + points['right_shoulder']) / 2
                bone(ident, 'shoulder_bar', points['left_shoulder'], points['right_shoulder'], width * .09)
                if 'head_center' in points:
                    bone(ident, 'neck', shoulders, points['head_center'], width * .09)
                if all(side + '_hip' in points for side in ('left', 'right')):
                    hips = (points['left_hip'] + points['right_hip']) / 2
                    torso = shape(ident, 'torso')
                    delta = shoulders - hips
                    torso.location = (shoulders + hips) / 2
                    torso.rotation_mode = 'QUATERNION'
                    torso.rotation_quaternion = delta.to_track_quat('Z', 'Y')
                    torso.scale = (width * .43, width * .26, max(.015, delta.length * .57))
            for side in ('left', 'right'):
                hand = frame['hands'][side]
                if hand is None or any(p[3] < THRESHOLD for p in hand):
                    continue
                joints = [Vector(screen_point(p)) for p in hand]
                for number, position in enumerate(joints):
                    sphere(ident, side + ' hand joint ' + str(number), position, width * .025)
                for a, b in FINGER_LINKS:
                    bone(ident, side + ' finger ' + str(a) + '-' + str(b), joints[a], joints[b], width * .018)
        scene.render.filepath = str(output / ('frame-%06d.png' % index))
        bpy.ops.render.render(write_still=True)
        if index % 24 == 0:
            print('Duo clay render: %s/%s frames' % (index + 1, args.frame_limit), flush=True)
    summary['engine'] = scene.render.engine
    (output / 'render-summary.json').write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
    print('Duo clay render completed: %s frames.' % args.frame_limit, flush=True)
    return 0


if __name__ == '__main__':
    arguments = sys.argv[sys.argv.index('--') + 1:] if '--' in sys.argv else sys.argv[1:]
    try:
        raise SystemExit(main(arguments))
    except (ValueError, OSError, KeyError, TypeError) as error:
        print('Duo clay render stopped: ' + str(error), file=sys.stderr)
        raise SystemExit(1)

from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from scripts import compare_duo_pose_detection as diagnostic
from scripts.extract_motion_pose import BODY_INDICES, ExtractionError
from tests.test_duo_motion import body, pose_landmarks

PRIVATE_URL = 'https://media.example/private.mp4?signature=NEVER_LOG_THIS'


class PoseComparisonTests(unittest.TestCase):
    def fixture(self, total_frames=780, source_fps=30):
        state = {'tasks': [], 'decoded': 0, 'released': False}
        class Capture:
            def isOpened(self): return True
            def get(self, code): return source_fps
            def read(self):
                index = state['decoded']
                if index >= total_frames:
                    return False, None
                state['decoded'] += 1
                return True, SimpleNamespace(shape=(1280, 720, 3), source_index=index)
            def release(self): state['released'] = True
        class Base:
            Delegate = SimpleNamespace(CPU='CPU')
            def __init__(self, **kwargs): self.settings = kwargs
        class Task:
            def __init__(self, options):
                self.options, self.calls, self.closed = options, [], False
                self.model = Path(options['base_options'].settings['model_asset_path']).stem
                self.mode = options['running_mode']
                state['tasks'].append(self)
            def __enter__(self): return self
            def __exit__(self, *args): self.closed = True
            def observed(self, image, stamp):
                self.calls.append((image['data'].source_index, stamp, image['data'].shape))
                count = {('full', 'VIDEO'): 1, ('full', 'IMAGE'): 2,
                         ('heavy', 'VIDEO'): 2, ('heavy', 'IMAGE'): 3}[self.model, self.mode]
                poses = [pose_landmarks(body(x)) for x in (.25, .5, .75)[:count]]
                if self.model == 'heavy' and self.mode == 'VIDEO':
                    poses[1][BODY_INDICES['left_shoulder']].visibility = .1
                return SimpleNamespace(pose_landmarks=poses)
            def detect_for_video(self, image, stamp):
                assert self.mode == 'VIDEO'
                return self.observed(image, stamp)
            def detect(self, image):
                assert self.mode == 'IMAGE'
                return self.observed(image, None)
        cv2 = SimpleNamespace(VideoCapture=lambda path: Capture(), CAP_PROP_FPS=1,
            INTER_AREA=3, COLOR_BGR2RGB=4,
            resize=lambda frame, size, interpolation: SimpleNamespace(
                shape=(size[1], size[0], 3), source_index=frame.source_index),
            cvtColor=lambda frame, code: frame)
        vision = SimpleNamespace(RunningMode=SimpleNamespace(VIDEO='VIDEO', IMAGE='IMAGE'),
            PoseLandmarkerOptions=lambda **kwargs: kwargs,
            PoseLandmarker=SimpleNamespace(create_from_options=Task))
        mp = SimpleNamespace(tasks=SimpleNamespace(vision=vision, BaseOptions=Base),
            Image=lambda **kwargs: kwargs, ImageFormat=SimpleNamespace(SRGB=1))
        self.state = state
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / 'private-original.mp4'
            source.write_bytes(b'\0\0\0\x20ftyp' + b'x' * 24)
            with patch.dict('sys.modules', {'cv2': cv2, 'mediapipe': mp}):
                result = diagnostic.compare_source(source, {'full': Path('full.task'), 'heavy': Path('heavy.task')})
        return result

    def test_four_modes_use_identical_real_frames_and_fresh_video_state_without_lower_thresholds(self):
        result = self.fixture()
        self.assertEqual(result['samples_per_variant'], 28)
        self.assertEqual(result['variant_count'], 4)
        self.assertFalse(result['tracking_quality_verified'])
        self.assertEqual(len(self.state['tasks']), 28)
        for window, start in zip(result['windows'], diagnostic.WINDOW_STARTS):
            expected = [start * 30 + round(i / 24 * 30) for i in range(4)]
            for key, samples in window['variants'].items():
                self.assertEqual([s['source_frame_index'] for s in samples], expected)
                self.assertEqual([s['timestamp_ms'] for s in samples], [0, 42, 83, 125])
            self.assertEqual([s['detected_pose_count'] for s in window['variants']['full_video']], [1] * 4)
            self.assertEqual([s['detected_pose_count'] for s in window['variants']['full_image']], [2] * 4)
            # Heavy may detect two poses yet still miss a required shoulder.
            self.assertEqual([s['usable_body_count'] for s in window['variants']['heavy_video']], [1] * 4)
            # A third person remains explicitly observable, never discarded.
            self.assertEqual([s['detected_pose_count'] for s in window['variants']['heavy_image']], [3] * 4)
        for task in self.state['tasks']:
            self.assertTrue(task.closed)
            self.assertEqual(task.options['num_poses'], 3)
            for name in ('min_pose_detection_confidence', 'min_pose_presence_confidence', 'min_tracking_confidence'):
                self.assertEqual(task.options[name], .5)
            self.assertFalse(task.options['output_segmentation_masks'])
            self.assertEqual([call[2] for call in task.calls], [(1024, 576, 3)] * 4)
            self.assertEqual([call[1] for call in task.calls], [0, 42, 83, 125] if task.mode == 'VIDEO' else [None] * 4)
        self.assertEqual(self.state['decoded'], 545)
        self.assertTrue(self.state['released'])
        for forbidden in ('pose_landmarks', 'world_landmarks', 'private-original', '"x":', '"frames":'):
            self.assertNotIn(forbidden, json.dumps(result))

    def test_incomplete_source_cannot_claim_full_comparison_or_invent_last_frame(self):
        with self.assertRaisesRegex(ExtractionError, 'source_video_too_short'):
            self.fixture(total_frames=544)
        self.assertEqual(self.state['tasks'], [])
        self.assertTrue(self.state['released'])

    def test_invalid_fps_stops_before_detection(self):
        for fps in (float('nan'), 0, 241):
            with self.subTest(fps=fps), self.assertRaisesRegex(ExtractionError, 'unsupported_source_fps'):
                self.fixture(source_fps=fps)
            self.assertEqual(self.state['tasks'], [])
            self.assertTrue(self.state['released'])

    def test_fixed_verified_source_only_and_private_bytes_removed(self):
        reference = SimpleNamespace(video_id=diagnostic.SOURCE_ID, author=diagnostic.SOURCE_AUTHOR, url=PRIVATE_URL)
        paths = []
        def download(url, target):
            self.assertEqual(url, PRIVATE_URL)
            self.assertEqual(target.parent.stat().st_mode & 0o777, 0o700)
            target.write_bytes(b'private source')
            paths.append(target)
            return {'verified': True}
        resolver, downloader = Mock(return_value=reference), Mock(side_effect=download)
        models = Mock(return_value=({'full': Path('full.task'), 'heavy': Path('heavy.task')}, {}))
        comparator = Mock(return_value={'tracking_quality_verified': False})
        kwargs = dict(resolver=resolver, downloader=downloader, models=models, comparator=comparator)
        result = diagnostic.diagnose(**kwargs)
        self.assertEqual(result['status'], 'diagnostic_completed')
        self.assertFalse(result['comparison']['tracking_quality_verified'])
        self.assertTrue(all(not path.parent.exists() for path in paths))
        resolver.assert_called_once_with(diagnostic.SOURCE_URL)
        self.assertNotIn(PRIVATE_URL, json.dumps(result))
        for field, value in (('video_id', 'another'), ('author', 'another')):
            previous = getattr(reference, field)
            setattr(reference, field, value)
            self.assertEqual(diagnostic.diagnose(**kwargs)['reason'], 'source_identity_mismatch')
            setattr(reference, field, previous)
        self.assertEqual(downloader.call_count, 1)
        downloader.side_effect = None
        downloader.return_value = {'verified': False}
        self.assertEqual(diagnostic.diagnose(**kwargs)['reason'], 'reference_download_not_verified')
        self.assertEqual(models.call_count, 1)
        self.assertEqual(comparator.call_count, 1)

    def test_failures_never_echo_upstream_private_text(self):
        for error in (RuntimeError(PRIVATE_URL), ExtractionError(PRIVATE_URL), ExtractionError('source_video_too_short')):
            with self.subTest(error=type(error).__name__):
                result = diagnostic.diagnose(resolver=Mock(side_effect=error))
                self.assertEqual(result['status'], 'stopped')
                self.assertNotIn(PRIVATE_URL, json.dumps(result))
                self.assertNotIn('comparison', result)

    def test_only_fixed_public_model_gets_with_bounded_validated_bundles(self):
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, 'w') as archive:
            archive.writestr('pose_detector.tflite', b'a' * 700)
            archive.writestr('pose_landmarks_detector.tflite', b'b' * 700)
        data = bundle.getvalue()
        requests = []
        class Response(io.BytesIO):
            status = 200
            def __init__(self, request):
                super().__init__(data)
                self.url = request.full_url
            def geturl(self): return self.url
        def opened(request, timeout):
            requests.append(request)
            self.assertEqual(timeout, 30)
            return Response(request)
        opener = Mock(open=Mock(side_effect=opened))
        with tempfile.TemporaryDirectory() as temporary, patch.object(diagnostic, 'build_opener', return_value=opener) as build:
            paths, fingerprints = diagnostic.download_models(temporary)
            self.assertEqual(set(paths), {'full', 'heavy'})
            self.assertEqual([r.full_url for r in requests], list(diagnostic.MODEL_URLS.values()))
            self.assertTrue(all(r.get_method() == 'GET' and r.data is None and not r.has_header('Authorization') for r in requests))
            self.assertTrue(all(call.args == (diagnostic._NoRedirect,) for call in build.call_args_list))
            for value in fingerprints.values():
                self.assertEqual(value, {'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)})
            with patch.object(diagnostic, 'MAX_MODEL_BYTES', 1024), self.assertRaisesRegex(ExtractionError, 'model_download_too_large'):
                diagnostic.download_models(temporary)
            opener.open.side_effect = lambda request, timeout: SimpleNamespace()  # invalid HTTP response
            with self.assertRaisesRegex(ExtractionError, 'model_download_failed'):
                diagnostic.download_models(temporary)

    def test_main_is_github_only_suppresses_native_logs_and_never_claims_tracking_pass(self):
        with patch.object(diagnostic, 'diagnose') as run:
            for environment, args in (({}, []), ({'GITHUB_ACTIONS': 'true'}, ['arbitrary-video'])):
                with patch.dict(os.environ, environment, clear=True), redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(diagnostic.main(args), 1)
                    self.assertEqual(json.loads(output.getvalue())['reason'], 'fixed_github_diagnostic_required')
            run.assert_not_called()
        expected = {'status': 'diagnostic_completed', 'comparison': {'tracking_quality_verified': False}}
        def noisy():
            print(PRIVATE_URL)
            os.write(2, PRIVATE_URL.encode())
            return expected
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}, clear=True), \
                patch.object(diagnostic, 'diagnose', side_effect=noisy), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(diagnostic.main([]), 0)
            self.assertEqual(json.loads(output.getvalue()), expected)
            self.assertEqual(len(output.getvalue().splitlines()), 1)


if __name__ == '__main__':
    unittest.main()

import copy
from datetime import datetime
import hashlib
from importlib.util import find_spec
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from scripts import run_agent_motion as editor
from scripts.agent_film_planner import FilmPlanError
from scripts.extract_motion_pose import ExtractionError


class AgentMotionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.site = Path(self.temp.name)
        (self.site / 'characters').mkdir()
        (self.site / 'data').mkdir()
        raw = b'fixture for verified file identity'
        (self.site / 'characters/a.png').write_bytes(raw)
        self.photo = dict(id='role-a', name='Rin', character_group='Matthew', ip='Example', cast_type='solo', material_group='male',
             asset_kind='portrait', enabled=True, auto_match_eligible=True, auto_match_blockers=[],
             sha256=hashlib.sha256(raw).hexdigest(), image_url='https://raw.githubusercontent.com/'
             + editor.REPOSITORY + '/' + 'a'*40 + '/site/characters/a.png')
        self.source = dict(id='tiktok-7700000000000000000', url='https://www.tiktok.com/@s/video/7700000000000000000',
             source_kind='chatgpt_work', original_watched=True, title='Sleeve tug', material_group='male',
             kind='hands', transformation='none', checks={'solo':True,'fixed_camera':True}, metrics={'views':1000000, 'likes':100000},
             metric_display={'views':'1,000,000','likes':'100,000'}, motion_summary='A turn, then a sleeve tug.',
             recreation_notes='Repeat the visible turn and sleeve tug with the character in a fixed camera shot.',
             last_seen_at='2026-11-22T14:00:00Z', related_videos=[dict(
                 url=f'https://www.tiktok.com/@p{i}/video/{7700000000000000000+i}', same_pattern=True,
                 original_watched=True,note='Same turn and sleeve tug.') for i in (1, 2)])
        self.plan = dict(provider='openrouter', model='openai/test-model', execution_host='cloudflare', source_id=self.source['id'], source_url=self.source['url'],
             material_group='male', cast_type='solo', photo_ids=['role-a'], caption='the sleeve had one job',
             hashtags=['#SleeveTug','#CharacterEdit'], hook='did you catch the turn',
             shots=[dict(photo_id='role-a',framing=f,overlay=t) for f,t in (
                  ('wide','did you catch the turn'),('medium','watch the sleeve'),('close','there it is'))])
        self.doc = {'items':[]}
        self.events = []
        self.planner = Mock(return_value=self.plan)
        def invoke_planner(*args, before_inference, **kwargs):
            before_inference()
            return self.planner.return_value
        self.planner.side_effect = invoke_planner
        self.renderer = Mock(return_value=None)

    def run_slot(self, slot='2026-11-22-evening'):
        return editor.produce(self.doc, [self.photo], {'videos':[self.source]}, self.site, '7', slot,
             lambda d: self.events.append(d['items'][0]['status']), self.planner, self.renderer)

    def test_schedule_uses_new_york_day_and_hour(self):
        for day, offset in [('2026-07-03','-04:00'), ('2026-11-25','-05:00')]:
            for clock, tag in [('08:59', None), ('09:00','morning'), ('13:59','morning'),
                               ('14:00','afternoon'), ('17:59','afternoon'), ('18:00','evening')]:
                self.assertEqual(editor.current_slot(datetime.fromisoformat(day + 'T' + clock + offset)),
                                 day + '-' + tag if tag else None)

    def completed_film(self, slot, stamp, key, method=editor.METHOD):
        digest = hashlib.sha256(key.encode()).hexdigest()
        film = dict(kind='character', generation_method=method, sequence_slot=slot, generated_at=stamp,
                    sha256=digest, video_path=f'generated/video-{digest[:24]}.mp4')
        if method == editor.NAMED_METHOD and slot in editor.NAMED:
            film.update(trend_id=editor.NAMED[slot]['source_id'], source_url=editor.NAMED[slot]['url'],
                        selection_basis=editor.SELECTION)
        return film

    def test_evening_catches_up_three_slots_and_repeat_produces_nothing(self):
        at = datetime.fromisoformat('2026-11-26T02:01:00+00:00')
        completed = []

        def archive(doc, catalog, discovery, site, run, slot, save):
            completed.append(self.completed_film(slot, at.isoformat(), slot))
            (site/'data/creations.json').write_text(json.dumps({'items':completed}))
            return True

        args = (self.doc, [], {}, self.site, '123', None, lambda: at, archive)
        self.assertEqual(editor.produce_due(*args), 3)
        self.assertEqual([f['sequence_slot'] for f in completed],
                         ['2026-11-25-morning','2026-11-25-afternoon','2026-11-25-evening'])
        self.assertEqual(editor.produce_due(*args), 0)

    def test_resumed_older_film_and_authentic_original_count_by_new_york_completion_day(self):
        at = datetime.fromisoformat('2026-11-26T02:01:00+00:00')
        stamp = at.isoformat()
        yesterday = self.completed_film('2026-11-24-evening',stamp,'old reservation')
        original = self.completed_film('2026-11-25-evening',stamp,'original','original_character_edit')
        test_clip = self.completed_film('irrelevant',stamp,'test','api_test')
        clips = [yesterday,yesterday,original,test_clip]
        self.assertEqual(editor.next_slot(at, clips, []), '2026-11-25-morning')
        clips.append(self.completed_film('2026-11-25-morning',stamp,'last one'))
        self.assertIsNone(editor.next_slot(at, clips, []))
        next_day = datetime.fromisoformat('2026-11-26T14:01:00+00:00')
        self.assertEqual(editor.next_slot(next_day, clips, []), '2026-11-26-morning')

    def test_one_waiting_run_stops_without_reserving_three_paid_plans(self):
        producer = Mock(return_value=False)
        at = datetime.fromisoformat('2026-11-25T23:10:00-05:00')
        self.assertEqual(editor.produce_due(self.doc, [], {}, self.site, '7', None, lambda: at, producer), 0)
        self.assertEqual(producer.call_count, 1)

    def test_old_terminal_attention_does_not_starve_other_due_slots(self):
        at = datetime.fromisoformat('2026-11-25T21:00:00-05:00')
        rows = [dict(generation_method=editor.METHOD, sequence_slot='2026-11-25-morning', status='needs_attention')]
        self.assertEqual(editor.next_slot(at, [], rows), '2026-11-25-afternoon')

    def test_final_morning_no_fit_is_never_recharged_and_afternoon_can_finish(self):
        at = datetime.fromisoformat('2026-12-02T14:05:00-05:00')
        rejected = {'id': 'agent-2026-12-02-morning', 'sequence_slot': '2026-12-02-morning',
            'generation_method': editor.METHOD, 'status': 'needs_attention', 'stage': 'planning',
            'error_code': 'no_fit', 'plan_reserved_at': '2026-12-02T16:07:00Z'}
        before = copy.deepcopy(rejected)
        self.doc['items'].append(rejected)
        self.renderer.return_value = self.site / 'unused-motion.mp4'
        def cut(raw, shots, target):
            target.write_bytes(b'finished afternoon film')
        def archive(site, videos, run, repository):
            raw = videos[0][0]
            digest = hashlib.sha256(raw).hexdigest()
            film = {'kind': 'character', 'sha256': digest, 'video_path': 'generated/video-' + digest[:24] + '.mp4',
                    'poster_path': 'generated/video-' + digest[:24] + '.jpg'}
            (site / 'data/creations.json').write_text(json.dumps({'items': [film]}))
        def produce(*args):
            return editor.produce(*args, planner=self.planner, motion_renderer=self.renderer)
        with patch.object(editor, 'finish_cut', side_effect=cut), patch.object(editor, 'merge', side_effect=archive), \
                patch.object(editor, 'now', return_value=at.isoformat()):
            args = (self.doc, [self.photo], {'videos': [self.source]}, self.site, '7', lambda d: None, lambda: at, produce)
            self.assertEqual(editor.produce_due(*args), 1)
            self.assertEqual(editor.produce_due(*args), 0)
        self.assertEqual(rejected, before)
        self.assertEqual([r['sequence_slot'] for r in self.doc['items']],
                         ['2026-12-02-afternoon', '2026-12-02-morning'])
        self.planner.assert_called_once()
        self.renderer.assert_called_once()

    def test_real_unpaid_duo_quality_failure_is_saved_before_solo_production_continues(self):
        from scripts import duo_generation
        from scripts.generation_policy import DEFAULT
        at = datetime.fromisoformat('2026-12-02T14:05:00-05:00')
        (self.site / 'data/generation-policy.json').write_text(json.dumps(dict(DEFAULT, duo_generation_status='enabled')))
        raw = b'Independent Lumen original photo fixture'
        (self.site / 'characters/b.png').write_bytes(raw)
        cast = [dict(self.photo, canonical_for_role=True), dict(self.photo, canonical_for_role=True,
            id='role-b', name='Lumen', character_group='Lumen', sha256=hashlib.sha256(raw).hexdigest(),
            image_url=self.photo['image_url'].replace('/a.png', '/b.png'))]
        source = dict(self.source, participant_count=2, checks={'solo': False, 'fixed_camera': True})
        planning, rendering = Mock(), Mock()
        def reject_motion(document, row, *args):
            row.update(stage='wardrobe')
            raise ExtractionError('duo_no_clear_window', {'windows': [{'start_seconds': 0, 'reason': 'body_tracking_insufficient'}]})
        def run_duo(doc, catalog, discovery, site, run, save, clock):
            return duo_generation.produce_duo(doc, source, cast, site, run, save, '2026-12-02-morning',
                window_preparer=reject_motion, planner=planning, video_renderer=rendering)
        persisted = self.site / 'data/pipeline.json'
        def save(doc):
            persisted.write_text(json.dumps(doc))
            return 'b' * 40
        solo = Mock(return_value=1)
        with patch.object(duo_generation, 'CAST', [(p['character_group'], p['id'], p['sha256']) for p in cast]), \
                patch('scripts.wardrobe_generation.prepare_wardrobe') as wardrobe:
            count = editor.produce_day(self.doc, cast, {'videos': [source]}, self.site, '7', save, lambda: at,
                                       duo_producer=run_duo, solo_producer=solo)
            wardrobe.assert_not_called()
        self.assertEqual(count, 1)
        row = self.doc['items'][0]
        self.assertEqual(row['error_code'], 'duo_no_clear_window')
        self.assertEqual(json.loads(persisted.read_text())['items'][0], row)
        self.assertFalse(any(row.get(k) for k in ('agent_plan', 'plan_reserved_at', 'remote_id', 'submission_reserved')))
        planning.assert_not_called()
        rendering.assert_not_called()
        solo.assert_called_once()

    def test_only_durably_saved_known_unpaid_duo_failures_can_be_isolated(self):
        at = datetime.fromisoformat('2026-12-02T14:05:00-05:00')
        cases = ['unknown_exception', 'unknown_reason', 'no_save', 'save_failure', 'missing_commit',
                 'paid_plan', 'paid_video', 'mutated_after_save', 'old_unchanged_failure']
        for case in cases:
            with self.subTest(case=case):
                doc = {'items': []}
                row = {'id': 'duo-test', 'generation_method': 'duo_motion', 'status': 'needs_attention',
                       'stage': 'motion', 'error_code': 'duo_no_clear_window'}
                if case == 'old_unchanged_failure':
                    doc['items'].append(copy.deepcopy(row))
                def save(current):
                    if case == 'save_failure':
                        raise RuntimeError('Failed to persist checkpoint')
                    return '' if case == 'missing_commit' else 'b' * 40
                def fail(doc, catalog, discovery, site, run, checkpoint, clock):
                    if case == 'unknown_exception':
                        raise RuntimeError('Unclassified failure')
                    if case == 'unknown_reason':
                        row['error_code'] = 'required_cpu_dependencies_missing'
                    if case == 'paid_plan':
                        row['plan_reserved_at'] = 'already reserved'
                    if case == 'paid_video':
                        row['remote_id'] = 'existing provider task'
                    doc['items'] = [row]
                    if case != 'no_save':
                        checkpoint(doc)
                    if case == 'mutated_after_save':
                        row['revision'] = 2
                    raise ExtractionError(row['error_code'])
                solo = Mock()
                with self.assertRaises((RuntimeError, ExtractionError)):
                    editor.produce_day(doc, [], {}, self.site, '7', save, lambda: at,
                                       duo_producer=fail, solo_producer=solo)
                solo.assert_not_called()

    def test_only_two_named_slots_on_november_23_in_new_york(self):
        first, second = editor.NAMED
        clocks = ['2026-11-23T02:00:00+00:00','2026-11-23T13:59:00+00:00',
                  '2026-11-23T14:00:00+00:00','2026-11-24T04:59:00+00:00']
        for stamp, expected in zip(clocks, [[], [], [first, second], [first, second]]):
            self.assertEqual(editor.due_slots(datetime.fromisoformat(stamp)), expected)
        at = datetime.fromisoformat(clocks[-1])
        stale = dict(generation_method=editor.METHOD, sequence_slot='2026-11-21-morning',status='generating_video')
        self.assertEqual(editor.next_slot(at, [], [stale]), first)
        producer = Mock(return_value=False)
        editor.produce_due({'items':[stale]}, [], {}, self.site, '7', None, lambda: at, producer)
        self.assertEqual([call.args[5] for call in producer.call_args_list], [first, second])
        films = [self.completed_film(s,at.isoformat(),s,editor.NAMED_METHOD) for s in [first,second]]
        unrelated = [self.completed_film(f'other-{i}', at.isoformat(),f'different-{i}') for i in range(2)]
        self.assertEqual(editor.next_slot(at, unrelated, []), first)
        self.assertEqual(editor.next_slot(at, [dict(films[0],trend_id='wrong')], []), first)
        self.assertIsNone(editor.next_slot(at, films, [stale]))
        named_row = dict(generation_method=editor.NAMED_METHOD, sequence_slot=first,status='agent_planning')
        tomorrow = datetime.fromisoformat('2026-11-24T15:00:00+00:00')
        self.assertEqual(editor.next_slot(tomorrow, [], [named_row]), '2026-11-24-morning')
        named_row.update(remote_id='existing-provider-id',status='generating_video')
        self.assertEqual(editor.next_slot(tomorrow, [], [named_row]), first)

    def test_selected_reference_keeps_missing_metrics_and_editorial_cast_separate(self):
        first, second = editor.NAMED
        raw = dict(self.source, id=editor.NAMED[second]['source_id'],url=editor.NAMED[second]['url'],
                   title='bay',material_group='unknown',checks={'solo':True,'fixed_camera':True},
                   transformation='unknown',motion_summary='服装及动作不限定男女角色用途。',
                   related_videos=[],metrics={'views':None,'likes':4752},metric_display={})
        selected = editor.named_source(second,raw)
        self.assertEqual(selected, editor.named_source(second,selected))
        self.assertIsNone(editor.named_source(first,raw))
        self.assertIsNone(editor.named_source(second,dict(raw,original_watched=False)))
        self.assertIsNone(editor.named_source(second,dict(raw,checks={'solo':False,'fixed_camera':True})))
        self.assertIsNone(editor.named_source(second,dict(raw,url=editor.NAMED[first]['url'])))
        self.assertEqual((selected['source_material_group'],selected['source_transformation']),('unknown','unknown'))
        self.assertEqual((selected['material_group'],selected['transformation']),('male','none'))
        self.assertEqual(editor.capture_inputs({'videos':[raw]}, [self.photo], set()),([],[]))
        self.planner.return_value = dict(self.plan, source_id=raw['id'],source_url=raw['url'],selection_basis=editor.SELECTION)
        editor.produce(self.doc, [self.photo], {'videos':[raw]}, self.site,'7',second,
                       lambda doc: None, self.planner,self.renderer)
        self.planner.assert_called_once()
        self.renderer.assert_called_once()
        row = self.doc['items'][0]
        self.assertFalse(row['trend_verified'])
        self.assertEqual(row['generation_method'],editor.NAMED_METHOD)
        self.assertEqual(row['source_metrics'],{'views':None,'likes':4752})
        self.assertEqual(row['source_peers'],[])

    def test_only_vetted_sources_with_approved_same_group_role_can_reach_openai(self):
        for changes, status in [({'recreation_notes':''}, 'waiting_trend'), ({'checks':{'solo':False,'fixed_camera':True}}, 'waiting_trend'),
            ({'material_group':'female'},'waiting_trend'), ({'kind':'pov'},'waiting_trend'),
            ({'transformation':'unknown'},'waiting_material')]:
            original = copy.deepcopy(self.source)
            self.source.update(changes)
            self.assertFalse(self.run_slot())
            self.assertEqual(self.doc['items'][0]['status'], status)
            self.source = original
        self.photo['enabled']=False
        self.assertFalse(self.run_slot())
        self.planner.assert_not_called()
        self.renderer.assert_not_called()

    def test_openai_failure_recorded_without_resubmitting_or_rendering(self):
        self.planner.side_effect = FilmPlanError('insufficient_quota')
        self.assertFalse(self.run_slot())
        self.assertFalse(self.run_slot())
        self.planner.assert_called_once()
        self.renderer.assert_not_called()
        self.assertEqual(self.doc['items'][0]['error_code'], 'insufficient_quota')

    def test_pending_job_resumes_across_slots_without_a_second_planning_call(self):
        self.assertFalse(self.run_slot())
        self.assertFalse(self.run_slot('2026-11-23-morning'))
        self.planner.assert_called_once()
        self.assertEqual(self.renderer.call_count, 2)
        self.assertEqual(len(self.doc['items']), 1)
        self.assertEqual(self.doc['items'][0]['source_peers'][0]['creator'], 'p1')

    def test_existing_remote_job_recovers_its_saved_character_after_casting_policy_changes(self):
        self.assertFalse(self.run_slot())
        row = self.doc['items'][0]
        row.update(remote_id='provider-existing', character='Kai', character_id=self.photo['id'],
                   source_id=self.source['id'], character_image=self.photo['image_url'],
                   motion_binding=[self.source['id'],self.source['url'],self.photo['id'],self.photo['sha256']])
        self.photo.update(enabled=False,character_group='Kai')
        self.renderer.reset_mock()
        self.assertFalse(self.run_slot())
        self.planner.assert_called_once()
        self.renderer.assert_called_once()
        self.assertEqual(self.renderer.call_args.args[3]['name'],'Kai')
        self.assertEqual(row['remote_id'],'provider-existing')
        row['motion_binding'][-1]='0'*64
        self.renderer.reset_mock()
        self.assertFalse(self.run_slot())
        self.renderer.assert_not_called()
        self.assertEqual(row['error_code'],'stale_plan')

    def test_worker_request_failure_leaves_no_model_reservation(self):
        self.planner.side_effect = FilmPlanError('planner_request_unavailable')
        self.assertFalse(self.run_slot())
        row = self.doc['items'][0]
        self.assertEqual(row['status'], 'waiting_openai')
        self.assertNotIn('plan_reserved_at', row)
        self.assertFalse(self.run_slot())
        self.assertEqual(self.planner.call_count, 2)
        self.renderer.assert_not_called()

    def test_unknown_prior_reservation_blocks_duplicate_paid_planning(self):
        self.doc['items']=[{'id':'agent-2026-11-22-evening','sequence_slot':'2026-11-22-evening',
                           'generation_method':'agent_motion','status':'agent_planning','plan_reserved_at':'yesterday'}]
        self.assertFalse(self.run_slot())
        self.assertEqual(self.doc['items'][0]['error_code'],'submission_uncertain')
        self.planner.assert_not_called()

    def run_source(self, source=None, discovery=None, save=None, **kwargs):
        source = source or self.source
        digits = source['id'].removeprefix('tiktok-')
        return editor.produce(self.doc, [self.photo], discovery or {'videos': [source]}, self.site, '7',
            kwargs.pop('slot', 'source-' + digits), save or (lambda document: None),
            planner=self.planner, motion_renderer=self.renderer, target_source_id=source['id'],
            request_id=kwargs.pop('request_id', 'agent-source-' + digits), **kwargs)

    def other_source(self):
        return dict(self.source, id='tiktok-7700000000000000099',
                    url='https://www.tiktok.com/@another/video/7700000000000000099')

    def test_target_source_is_saved_before_planning_and_unrelated_active_row_cannot_preempt_it(self):
        other = self.other_source()
        unrelated = {'id': 'agent-old-active', 'generation_method': editor.METHOD,
            'sequence_slot': '2026-12-01-morning', 'source_id': other['id'], 'source_url': other['url'],
            'status': 'generating_video', 'remote_id': 'other-paid-job'}
        self.doc['items'] = [unrelated]
        original = copy.deepcopy(unrelated)
        snapshots = []
        source = dict(self.source, url=self.source['url'] + '?share=ignored')
        def planning(trends, photos, *, before_inference, **kwargs):
            self.assertEqual([s['id'] for s in trends], [self.source['id']])
            self.assertEqual(trends[0]['url'], self.source['url'])
            self.assertEqual(len(snapshots), 1)
            bound = snapshots[0]['items'][0]
            self.assertEqual(bound['source_id'], self.source['id'])
            self.assertEqual(bound['source_url'], self.source['url'])
            self.assertEqual(bound['source_snapshot']['id'], self.source['id'])
            self.assertNotIn('plan_reserved_at', bound)
            before_inference()
            return self.plan
        self.planner.side_effect = planning
        self.assertFalse(self.run_source(source, {'videos': [other, source]},
            save=lambda doc: snapshots.append(copy.deepcopy(doc))))
        self.assertEqual(unrelated, original)
        self.assertEqual(self.doc['items'][0]['id'], 'agent-source-7700000000000000000')
        self.assertEqual(self.doc['items'][0]['source_snapshot']['url'], self.source['url'])
        self.assertEqual(self.renderer.call_args.args[2]['id'], self.source['id'])

    def test_each_no_fit_is_bound_once_and_does_not_reuse_unbound_legacy_paid_record(self):
        legacy = {'id': 'agent-2026-12-02-morning', 'generation_method': editor.METHOD,
            'sequence_slot': '2026-12-02-morning', 'status': 'needs_attention',
            'error_code': 'no_fit', 'plan_reserved_at': 'already-paid-legacy'}
        self.doc['items'] = [legacy]
        previous = copy.deepcopy(legacy)
        def rejected(*args, before_inference, **kwargs):
            before_inference()
            raise FilmPlanError('no_fit')
        self.planner.side_effect = rejected
        self.assertFalse(self.run_source())
        self.assertFalse(self.run_source())
        other = self.other_source()
        self.assertFalse(self.run_source(other, {'videos': [self.source, other]}))
        self.assertEqual(legacy, previous)
        self.assertEqual(self.planner.call_count, 2)
        self.assertEqual(len(self.doc['items']), 3)
        for row in self.doc['items'][:2]:
            self.assertEqual(row['error_code'], 'no_fit')
            self.assertTrue(row['plan_reserved_at'])
            self.assertEqual(row['source_snapshot']['id'], row['source_id'])
            self.assertEqual(row['planner_hold_reason'], '模型未返回具体拒绝原因。')
            self.assertFalse(row['planner_hold_reason_provided'])
        self.renderer.assert_not_called()

    def test_target_records_safe_specific_model_hold_reason_without_retrying(self):
        reason = 'The visible gesture cannot be matched confidently to the supplied reference.'
        def rejected(*args, before_inference, **kwargs):
            before_inference()
            error = FilmPlanError('no_fit')
            error.safe_reason = reason
            raise error
        self.planner.side_effect = rejected
        self.assertFalse(self.run_source())
        row = self.doc['items'][0]
        self.assertEqual(row['planner_hold_reason'], reason)
        self.assertTrue(row['planner_hold_reason_provided'])
        self.assertIn(reason, row['message'])
        self.assertEqual(row['source_id'], self.source['id'])
        self.assertFalse(self.run_source())
        self.planner.assert_called_once()

    def test_target_accepts_local_github_plan_and_preserves_legacy_cloudflare_plan_host(self):
        for host in ('github_actions', 'cloudflare'):
            with self.subTest(host=host):
                self.doc = {'items': []}
                self.plan['execution_host'] = host
                self.planner.reset_mock()
                self.renderer.reset_mock()
                self.assertFalse(self.run_source())
                self.assertEqual(self.doc['items'][0]['execution_host'], host)
                self.assertEqual(self.doc['items'][0]['agent_plan']['execution_host'], host)
                self.renderer.assert_called_once()
                self.assertFalse(self.run_source())
                self.planner.assert_called_once()

    def test_target_recovers_attention_remote_using_original_legacy_identity_without_discovery_or_current_photo(self):
        self.assertFalse(self.run_slot())
        row = self.doc['items'][0]
        original_slot, original_id = row['sequence_slot'], row['id']
        row.update(remote_id='existing-paid-video', status='needs_attention', character='Kai',
            source_id=self.source['id'], character_image=self.photo['image_url'],
            motion_binding=[self.source['id'], self.source['url'], self.photo['id'], self.photo['sha256']])
        binding, plan = copy.deepcopy(row['motion_binding']), copy.deepcopy(row['agent_plan'])
        self.photo.update(enabled=False, character_group='Kai')
        self.planner.reset_mock()
        self.renderer.reset_mock()
        self.assertFalse(self.run_source(discovery={'videos': []}))
        self.planner.assert_not_called()
        self.renderer.assert_called_once()
        self.assertIsNone(self.renderer.call_args.args[2])
        self.assertEqual(self.renderer.call_args.args[3]['name'], 'Kai')
        self.assertEqual((row['id'], row['sequence_slot'], row['remote_id']),
                         (original_id, original_slot, 'existing-paid-video'))
        self.assertEqual((row['motion_binding'], row['agent_plan']), (binding, plan))
        self.assertEqual(len(self.doc['items']), 1)

    def test_target_saved_plan_uses_bound_snapshot_after_discovery_turns_over_without_replanning(self):
        self.assertFalse(self.run_source())
        row = self.doc['items'][0]
        snapshot, reserved = copy.deepcopy(row['source_snapshot']), row['plan_reserved_at']
        self.planner.reset_mock()
        self.renderer.reset_mock()
        self.assertFalse(self.run_source(discovery={'videos': [self.other_source()]}))
        self.planner.assert_not_called()
        self.renderer.assert_called_once()
        self.assertEqual(self.renderer.call_args.args[2], snapshot)
        self.assertEqual(row['plan_reserved_at'], reserved)
        self.assertEqual(row['source_snapshot'], snapshot)

    def test_target_saved_plan_cannot_substitute_a_changed_character_photo(self):
        self.assertFalse(self.run_source())
        original_sha = self.doc['items'][0]['source_photo_sha256'][:]
        raw = b'replaced photograph bytes'
        (self.site / 'characters/a.png').write_bytes(raw)
        self.photo['sha256'] = hashlib.sha256(raw).hexdigest()
        self.planner.reset_mock()
        self.renderer.reset_mock()
        self.assertFalse(self.run_source())
        self.assertEqual(self.doc['items'][0]['error_code'], 'plan_outdated')
        self.assertEqual(self.doc['items'][0]['source_photo_sha256'], original_sha)
        self.planner.assert_not_called()
        self.renderer.assert_not_called()

    def test_target_binding_conflict_and_source_checkpoint_failure_stop_before_paid_calls(self):
        row = {'id': 'agent-old', 'sequence_slot': 'old', 'generation_method': editor.METHOD,
            'source_id': self.source['id'], 'trend_id': self.other_source()['id'], 'status': 'plan_ready'}
        self.doc['items'] = [row]
        before = copy.deepcopy(self.doc)
        with self.assertRaisesRegex(ValueError, 'Conflicting existing production bindings'):
            self.run_source()
        self.assertEqual(self.doc, before)
        self.doc['items'] = []
        with self.assertRaisesRegex(RuntimeError, 'checkpoint failed'):
            self.run_source(save=Mock(side_effect=RuntimeError('checkpoint failed')))
        self.planner.assert_not_called()
        self.renderer.assert_not_called()

    def test_target_unknown_paid_reservation_cannot_retry_and_ineligible_source_cannot_use_another(self):
        row = {'id': 'agent-source-7700000000000000000', 'sequence_slot': 'source-7700000000000000000',
            'generation_method': editor.METHOD, 'source_id': self.source['id'], 'source_url': self.source['url'],
            'status': 'agent_planning', 'plan_reserved_at': 'already-paid'}
        self.doc['items'] = [row]
        self.assertFalse(self.run_source())
        self.assertEqual(row['error_code'], 'submission_uncertain')
        self.assertEqual(row['plan_reserved_at'], 'already-paid')
        self.doc['items'] = []
        ineligible = dict(self.source, material_group='female')
        self.assertFalse(self.run_source(ineligible, {'videos': [self.other_source(), ineligible]}))
        self.assertEqual(self.doc['items'][0]['status'], 'waiting_trend')
        self.assertEqual(self.doc['items'][0]['source_id'], ineligible['id'])
        self.planner.assert_not_called()
        self.renderer.assert_not_called()

    def test_target_finishes_without_subtitles_pending_review_and_never_generates_twice(self):
        self.renderer.return_value = self.site / 'unused-motion.mp4'
        def render(document, row, source, character, scratch):
            row.update(wardrobe_binding={'source_id': source['id']}, wardrobe_binding_sha256='c' * 64,
                wardrobe_references=[{'character_id': character['id'], 'pinned_image_url': 'https://example.com/prepared.png'}],
                wardrobe_state={'analysis': {'reserved_at': 'private-ledger'}},
                clay_path='generated/clay.mp4', clay_sha256='d' * 64)
            return self.renderer.return_value
        self.renderer.side_effect = render
        def cut(raw, shots, target):
            target.write_bytes(b'finished independent source film')
        def archive(site, videos, run, repository):
            digest = hashlib.sha256(videos[0][0]).hexdigest()
            film = {'kind': 'character', 'sha256': digest, 'video_path': 'generated/video-' + digest[:24] + '.mp4',
                    'poster_path': 'generated/video-' + digest[:24] + '.jpg'}
            (site / 'data/creations.json').write_text(json.dumps({'items': [film]}))
        with patch.object(editor, 'finish_cut', side_effect=cut), patch.object(editor, 'merge', side_effect=archive):
            self.assertTrue(self.run_source())
            self.assertFalse(self.run_source())
        row = self.doc['items'][0]
        film = json.loads((self.site / 'data/creations.json').read_text())['items'][0]
        self.assertEqual(row['status'], 'pending_review')
        self.assertEqual(row['approval'], {'status': 'pending'})
        self.assertEqual(film['source_id'], self.source['id'])
        self.assertEqual(film['generation_request_id'], row['id'])
        self.assertEqual(film['character'], 'Matthew')
        for field in ('wardrobe_binding', 'wardrobe_binding_sha256', 'wardrobe_references', 'clay_path', 'clay_sha256'):
            self.assertEqual(film[field], row[field])
        self.assertNotIn('wardrobe_state', film)
        for item in (row, film):
            self.assertFalse(item['subtitles'])
            self.assertFalse(item['text_overlay'])
        self.planner.assert_called_once()
        self.renderer.assert_called_once()

    def test_main_uses_source_queue_and_preflight_is_read_only_without_daily_slot_limit(self):
        state = self.site / 'data/pipeline.json'
        state.write_text(json.dumps(self.doc))
        (self.site / 'data/characters.json').write_text(json.dumps({'items': [self.photo]}))
        (self.site / 'data/discovery.json').write_text(json.dumps({'videos': [self.source]}))
        output = self.site / 'preflight-output'
        ready, run = Mock(return_value=True), Mock(return_value=4)
        queue = SimpleNamespace(has_source_work=ready, run_source_queue=run)
        environment = {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': editor.REPOSITORY,
                       'GITHUB_REF': 'refs/heads/main', 'GITHUB_RUN_ID': '777', 'GITHUB_OUTPUT': str(output)}
        before = state.read_bytes()
        with patch.dict(os.environ, environment, clear=True), patch.dict('sys.modules', {'scripts.source_generation_queue': queue}), \
                patch.object(editor, 'SITE', self.site), patch.object(editor, 'STATE', state), \
                patch.object(editor, 'checkpoint') as persist, patch.object(editor, 'produce_day') as daily, \
                patch.object(editor, 'next_slot') as slots, patch.object(editor.sys, 'argv', ['run_agent_motion.py', '--preflight']):
            editor.main()
            self.assertEqual(state.read_bytes(), before)
            self.assertEqual(output.read_text(), 'motion=true\nobserved_only=false\n')
            persist.assert_not_called()
            run.assert_not_called()
            slots.assert_not_called()
            with patch.object(editor.sys, 'argv', ['run_agent_motion.py']):
                editor.main()
            run.assert_called_once()
            self.assertEqual(run.call_args.args[3:5], (self.site, '777'))
            daily.assert_not_called()

    def test_real_cli_preflight_imports_installed_queue_without_network_or_state_mutation(self):
        from scripts import source_generation_queue
        self.assertTrue(callable(source_generation_queue.has_source_work))
        self.assertTrue(callable(source_generation_queue.run_source_queue))
        output = self.site / 'real-preflight-output'
        watched = [editor.STATE] + [editor.SITE / 'data' / name for name in
                                  ('characters.json', 'discovery.json', 'creations.json')]
        before = {path: path.read_bytes() for path in watched if path.exists()}
        # Execute the actual CLI/import graph, not a sys.modules replacement.
        # A Python audit guard makes any attempted network connection fail.
        harness = '''import runpy, sys
def forbid_network(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo'):
        raise AssertionError('Preflight must not access the network')
sys.addaudithook(forbid_network)
sys.argv = [sys.argv[1], '--preflight']
runpy.run_path(sys.argv[0], run_name='__main__')
'''
        environment = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'PYTHONDONTWRITEBYTECODE': '1',
            'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': editor.REPOSITORY, 'GITHUB_REF': 'refs/heads/main',
            'GITHUB_RUN_ID': '777', 'GITHUB_OUTPUT': str(output)}
        completed = subprocess.run([sys.executable, '-c', harness, str(editor.ROOT / 'scripts/run_agent_motion.py')],
            cwd=editor.ROOT, env=environment, capture_output=True, text=True, timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertRegex(output.read_text(), r'^motion=(?:true|false)\nobserved_only=false\n$')
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_finish_cut_never_renders_legacy_text_or_subtitle_streams(self):
        final = self.site / 'final.mp4'
        shots = [dict(framing=f, overlay='This legacy subtitle must never be drawn')
                 for f in ('wide', 'medium', 'close')]
        def encode(args, **kwargs):
            final.write_bytes(b'encoded-video')
        with patch.object(editor.subprocess, 'run', side_effect=encode) as process, \
                patch.object(editor, 'probe', return_value=(6.0, '720p', '9:16')):
            editor.finish_cut(self.site / 'motion.mp4', shots, final)
        args = process.call_args.args[0]
        filters = args[args.index('-filter_complex') + 1]
        self.assertEqual(args.count('-i'), 1)
        self.assertEqual(args[args.index('-map') + 1], '[out]')
        self.assertIn('concat=n=3:v=1:a=0', filters)
        self.assertIn('-an', args)
        for text in ('overlay', 'drawtext', 'subtitles', 'legacy subtitle'):
            self.assertNotIn(text, ' '.join(args))
        self.assertEqual(list(self.site.glob('shot-*.png')), [])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg required')
    def test_actual_edit_archive_and_repeat(self):
        raw = editor.SITE/'generated/video-36dc967ec3fc7e4cd1060f94.mp4'
        self.renderer.return_value=raw
        self.assertTrue(self.run_slot())
        self.assertFalse(self.run_slot())
        self.planner.assert_called_once()
        self.renderer.assert_called_once()
        self.assertEqual(self.events, ['agent_planning','plan_ready','rendering_sequence','generated'])
        f=json.loads((self.site/'data/creations.json').read_text())['items'][0]
        self.assertEqual((f['aspect_ratio'],f['duration'],f['generation_method']),('9:16',6,'agent_motion'))
        self.assertEqual(f['hook'],self.plan['shots'][0]['overlay'])
        self.assertEqual(f['peer_count'],2)
        self.assertLess(f['bytes'], editor.MAX_MEDIA)
        digest=hashlib.sha256((self.site/f['video_path']).read_bytes()).hexdigest()
        self.assertEqual(digest, f['sha256'])
        self.assertNotEqual(digest, hashlib.sha256(raw.read_bytes()).hexdigest())
        probe=subprocess.check_output(['ffprobe','-v','error','-show_entries','stream=codec_name',
                     '-of','default=nw=1:nk=1',str(self.site/f['video_path'])],text=True).strip()
        self.assertEqual(probe,'h264')


if __name__=='__main__':
    unittest.main()

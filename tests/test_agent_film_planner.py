import copy
from urllib.error import HTTPError
import json
import os
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from scripts.agent_film_planner import OPENROUTER, WORKER, PLANNER_CONTRACT_VERSION, FilmPlanError, _post, plan_film, plan_named_film


def trend(gender='male'):
    url = 'https://www.tiktok.com/@somebody/video/7700000000000000000'
    return {'id': 'tiktok-7700000000000000000', 'url': url, 'transformation': 'none', 'source_kind': 'chatgpt_work', 'original_watched': True,
            'material_group': gender, 'kind': 'hands', 'checks': {'solo': True, 'fixed_camera': True}, 'metrics': {'views': 1000000, 'likes': 100000},
            'metric_display': {'views': '1,000,000', 'likes': '100,000'}, 'title': 'Hold the look',
            'motion_summary': 'Turn on the first beat, eye contact and sleeve tug at the last beat.',
            'recreation_notes': 'Fixed framing and a simple visible gesture make the choreography reproducible.',
            'last_seen_at': '2026-11-22T14:00:00Z',
            'related_videos': [
                {'url': 'https://www.tiktok.com/@other' + str(i) + '/video/' + str(7700000000000000000 + i),
                 'same_pattern': True, 'original_watched': True, 'note': 'Same pause and sleeve tug.'}
                for i in [1, 2]]}


def photo(gender='male'):
    return {'id': 'role-' + gender, 'sha256': '1'*64, 'enabled': True, 'auto_match_eligible': True,
            'name': 'Rin', 'character_group':'Matthew', 'cast_type': 'solo', 'material_group': gender, 'ip': 'Night Shift',
            'image_url': 'https://raw.githubusercontent.com/yjr927/idore_tools/'+'1'*40+'/site/characters/Rin/face.png'}


def decision(gender='male'):
    return {'decision': 'render', 'trend_id': trend()['id'], 'shots': [
        {'photo_id': photo(gender)['id'], 'framing': f, 'overlay': o} for f, o in [
            ('wide', 'told him to act normal'), ('medium', 'the sleeve tug was rehearsed'),
            ('close', 'so was the look back')]], 'caption': 'that sleeve has been through three rehearsals',
            'hashtags': ['#CharacterEdit', '#SleeveTug']}


def transport(output, calls):
    def send(url, payload, key=None):
        calls.append((url, payload, key))
        if url == WORKER + 'request':
            content = [{'type':'text','text':'Only the verified slate.'}] + [
                {'type':'image_url','image_url':{'url':photo['image_url']}} for photo in payload['photos']]
            return {'planner_contract_version':PLANNER_CONTRACT_VERSION,
                    'source_ids':sorted(row['id'] for row in payload['trends']),
                    'photo_ids':sorted(row['photo_id'] for row in payload['photos']),
                    'model':payload['model'], 'messages':[{'role':'system','content':'Direct the cut.'},
                                                         {'role':'user','content':content}],
                    'response_format':{'type':'json_schema','json_schema':{'name':'test','schema':{}}}}
        if url == OPENROUTER:
            return {'choices':[{'finish_reason':'stop', 'message':{'content':json.dumps(output)}}]}
        if url == WORKER + 'accept':
            return json.loads(payload['response'])
        raise AssertionError('unexpected destination')
    return send


class PlannerTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node is required for the checkout compiler')
    def test_checkout_compiler_validates_without_network_or_inference(self):
        from scripts.agent_film_planner import _inference, _slate, _table
        candidates, photos = _table([trend()], [photo()], [])
        slate = _slate('openai/gpt-5.4-mini', 'transport-check', candidates, photos)
        with patch('scripts.agent_film_planner.build_opener', side_effect=AssertionError('no HTTP for compilation')):
            envelope = _post(WORKER + 'request', slate)
            with self.assertRaises(FilmPlanError) as caught:
                _post(WORKER + 'accept', {'slate': slate, 'response': '{"decision":"hold"}'})
        self.assertEqual(_inference(envelope, slate)['model'], slate['model'])
        self.assertEqual(caught.exception.code, 'invalid_output')

    def test_named_sources_plan_once_with_observed_counts_and_approved_editorial_cast(self):
        for name, creator, video, group, observed_group, likes in [
            ('momoko','itsmomoko.jp','7703265627972128021','female','female',37),
            ('bay','mybaybie','7709762212679683342','male','unknown',4752),
        ]:
            source = dict(trend(observed_group), id='tiktok-' + video, url=f'https://www.tiktok.com/@{creator}/video/{video}',
                          kind='hands', checks={'fixed_camera':True, 'solo':True}, transformation='unknown',
                          related_videos=[], metrics={'likes':likes,'views':None}, metric_display={},
                          motion_summary='观察到双手贴近脸侧，再交叉双臂。动作不限定男女角色用途。')
            calls = []
            output = dict(decision(group),trend_id=source['id'])
            slot = '2026-11-23-' + name
            result = plan_named_film([source], [photo('male'), photo('female')], slot=slot,
                                     api_key='fake-key', client=transport(output,calls))
            self.assertEqual(result['selection_basis'],'user_selected_reference')
            stored = calls[0][1]['trends'][0]
            self.assertEqual(stored['metrics'],{'views':None,'likes':likes})
            self.assertEqual((stored['source_material_group'],stored['material_group']), (observed_group,group))
            self.assertEqual((stored['source_transformation'],stored['transformation']),('unknown','none'))
            self.assertEqual(stored['other_creators'],0)
            self.assertEqual(sum(url == OPENROUTER for url,_,_ in calls),1)
            for planner, wrong_slot, reference in [
                (plan_film,slot,source), (plan_named_film,slot.replace('23','24'),source),
                (plan_named_film,slot,dict(source,url=source['url'].replace(creator,'unrelated'))),
                (plan_named_film,slot,dict(source,original_watched=False)),
            ]:
                with self.assertRaises(FilmPlanError):
                    planner([reference], [photo(group)], slot=wrong_slot, api_key='fake-key',
                            client=lambda *_: self.fail('unexpected request for unapproved source'))

    def test_worker_directs_one_openrouter_inference_for_male_solo_only(self):
        calls = []
        film = plan_film([trend('male')], [photo('male'), photo('female')], slot='evening',
                         api_key='fake-key', client=transport(decision('male'), calls))
        self.assertEqual([(url,key) for url,_,key in calls], [(WORKER+'request',None),(OPENROUTER,'fake-key'),(WORKER+'accept',None)])
        self.assertEqual(calls[0][1]['photos'][0]['photo_id'],'role-male')
        self.assertEqual(calls[1][1]['response_format']['type'],'json_schema')
        self.assertNotIn('fake-key', json.dumps([payload for _,payload,_ in calls]))
        self.assertEqual((film['provider'], film['execution_host'], film['material_group'], film['photo_ids']),
                         ('openrouter','github_actions', 'male', ['role-male']))
        self.assertTrue(film['model'].startswith('openai/'))
        self.assertTrue(all(shot['overlay'] == '' for shot in film['shots']))
        self.assertEqual(film['caption'], film['hook'])
        self.assertEqual(film['source_url'], trend()['url'])
        # Even an available matching female photo cannot override collection scope.
        with self.assertRaises(FilmPlanError) as rejected:
            plan_film([trend('female')], [photo('female')], slot='evening', api_key='fake-key',
                      client=lambda *_: self.fail('out-of-scope source reached a provider'))
        self.assertEqual(rejected.exception.code, 'waiting_trend')

    def test_empty_new_overlays_and_legacy_overlay_copy_are_both_recoverable(self):
        for overlay in ('', 'Old subtitle from a saved plan'):
            output = decision()
            for shot in output['shots']:
                shot['overlay'] = overlay
            film = plan_film([trend()], [photo()], slot='evening', api_key='fake-key',
                             client=transport(output, []))
            self.assertEqual([s['overlay'] for s in film['shots']], ['', '', ''])
            self.assertEqual(film['caption'], output['caption'])
            self.assertEqual(film['hashtags'], output['hashtags'])

    def test_hold_before_provider_for_missing_evidence_gender_or_safe_photos(self):
        cases = [
            (dict(trend(), related_videos=[]), photo(), 'waiting_trend'),
            (dict(trend(), recreation_notes=''), photo(), 'waiting_trend'),
            (dict(trend(), id='tiktok-7700000000000000001'), photo(), 'waiting_trend'),
            (trend('unknown'), photo(), 'waiting_trend'),
            (dict(trend(),transformation='makeup'), photo(), 'waiting_material'),
            (trend('female'), photo('male'), 'waiting_trend'),
            (dict(trend(), checks={'solo':False, 'fixed_camera':True}), photo(), 'waiting_trend'),
            (trend(), dict(photo(), enabled=False), 'waiting_material'),
            (trend(), dict(photo(), image_url='https://example.com/f.png'), 'waiting_material'),
        ]
        for source, image, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(FilmPlanError) as caught:
                    plan_film([source], [image], slot='morning', client=lambda _: self.fail('unexpected paid request'))
                self.assertEqual(caught.exception.code, expected)

    def test_missing_popularity_metrics_do_not_block_a_verified_motion_plan(self):
        source = dict(trend(), metrics={'views': None, 'likes': None}, metric_display=None)
        calls = []
        result = plan_film([source], [photo()], slot='evening', api_key='fake-key',
                           client=transport(decision(), calls))
        self.assertEqual(result['source_id'], source['id'])
        self.assertEqual(sum(url == OPENROUTER for url, _, _ in calls), 1)
        self.assertEqual(calls[0][1]['trends'][0]['metrics'], {'views': None, 'likes': None})

    def test_invalid_response_never_retries(self):
        valid = decision()
        bad_id = copy.deepcopy(valid)
        bad_id['shots'][2]['photo_id'] = 'role-female'
        options = [(bad_id, 'invalid_output'), (dict(valid, decision='hold'), 'invalid_output'),
                   (dict(valid, trend_id='made_up'), 'invalid_output'), (dict(valid, hashtags=['#viral','#fyp']), 'invalid_output'),
                   (dict(valid, caption='wait for it'), 'invalid_output')]
        for output, expected in options:
            calls = []
            with self.subTest(expected=expected):
                with self.assertRaises(FilmPlanError) as caught:
                    plan_film([trend()], [photo()], slot='morning', api_key='fake-key', client=transport(output, calls))
                self.assertEqual(caught.exception.code, expected)
                self.assertEqual(sum(call[0] == OPENROUTER for call in calls), 1)

    def test_missing_key_quota_and_ambiguous_submission_are_distinct(self):
        with self.assertRaises(FilmPlanError) as caught:
            plan_film([trend()], [photo()], slot='morning', api_key='')
        self.assertEqual(caught.exception.code, 'missing_key')
        for error, expected in [(HTTPError(OPENROUTER,402,'',{},None),'insufficient_quota'),
                                (OSError('unknown result'),'submission_uncertain')]:
            with patch('scripts.agent_film_planner.build_opener') as opener:
                opener.return_value.open.side_effect = error
                with self.assertRaises(FilmPlanError) as caught:
                    _post(OPENROUTER, {}, 'test-key-only')
                self.assertEqual(caught.exception.code, expected)
                self.assertEqual(opener.return_value.open.call_count, 1)
        with self.assertRaises(FilmPlanError):
            _post(WORKER + 'request', {}, 'must-not-transmit')

    def test_checkout_bridge_receives_no_credential_environment_and_preserves_failure_stage(self):
        for stage in ('request', 'accept'):
            url = WORKER + stage
            env = {'OPENROUTER_API_KEY':'private-provider-key','GITHUB_TOKEN':'private-github-key',
                   'NODE_OPTIONS':'--require=private-file','PATH':os.environ.get('PATH','')}
            with self.subTest(stage=stage), patch.dict(os.environ,env), patch('scripts.agent_film_planner.subprocess.run') as process:
                process.return_value.returncode = 1
                with self.assertRaises(FilmPlanError) as caught:
                    _post(url, {})
                child_env = process.call_args.kwargs['env']
                self.assertFalse(set(child_env) & {'OPENROUTER_API_KEY','GITHUB_TOKEN','NODE_OPTIONS'})
                self.assertNotIn('private', json.dumps(child_env))
                self.assertEqual(process.call_args.args[0][-1],stage)
                self.assertEqual(caught.exception.code, 'planner_' + stage + '_unavailable')
                self.assertNotIn('private', str(caught.exception))

    def test_stale_or_wrong_source_compiler_stops_before_paid_reservation(self):
        for tamper in ('version','source','photo'):
            calls=[]; reserve=unittest.mock.Mock()
            normal=transport(decision(),calls)
            def send(url,payload,key=None):
                answer=normal(url,payload,key)
                if url==WORKER+'request':
                    if tamper=='version': answer.pop('planner_contract_version')
                    elif tamper=='source': answer['source_ids']=['tiktok-7999999999999999999']
                    else: answer['photo_ids']=['unrelated']
                return answer
            with self.subTest(tamper=tamper), self.assertRaises(FilmPlanError) as caught:
                plan_film([trend()],[photo()],slot='source-test',api_key='fake-key',client=send,before_inference=reserve)
            self.assertEqual(caught.exception.code,'planner_contract_mismatch')
            reserve.assert_not_called()
            self.assertEqual([c[0]for c in calls],[WORKER+'request'])

    def test_hold_preserves_only_bounded_safe_specific_reason_and_never_retries_inference(self):
        second = dict(trend(), id='tiktok-7700000000000000009',
                      url='https://www.tiktok.com/@somebody/video/7700000000000000009')
        for reason,expected in [('The approved identity image is fully obscured.','The approved identity image is fully obscured.'),
                                ('https://private.invalid/token?x=secret',''),('sk-or-abcdefghijklmnop',''),('x'*501,'')]:
            calls=[]
            output={'decision':'hold','hold_reason_code':'identity_reference_unusable','hold_reason':reason}
            with self.subTest(reason=reason[:30]),self.assertRaises(FilmPlanError) as caught:
                plan_film([trend(),second],[photo()],slot='source-test',api_key='fake-key',client=transport(output,calls))
            self.assertEqual(caught.exception.code,'no_fit')
            self.assertEqual(caught.exception.safe_reason,expected)
            self.assertEqual(caught.exception.hold_reason_code,'identity_reference_unusable')
            self.assertEqual(sum(url==OPENROUTER for url,_,_ in calls),1)

    @unittest.skipUnless(shutil.which('node'), 'Node is required for the checkout compiler')
    def test_actual_qualified_source_is_compiled_as_fixed_motion_not_collector_operations(self):
        from scripts.agent_film_planner import _table,_slate,_inference
        source=dict(trend(),id='tiktok-7708009813573209351',url='https://www.tiktok.com/@shob777/video/7708009813573209351',
            metrics={'views':None,'likes':332200},title='ILLIT solo suit dance',
            motion_summary='First six seconds: one performer in a black suit, white shirt and blue tie; hands at waist, alternating weight and bent knees.',
            recreation_notes='本Work只采集交接，不启动额外付费生成或TikTok投递。')
        candidates,photos=_table([source],[photo()],[])
        slate=_slate('openai/gpt-5.4-mini','source-7708009813573209351',candidates,photos)
        envelope=_post(WORKER+'request',slate)
        payload=_inference(envelope,slate)
        context=json.loads(payload['messages'][1]['content'][0]['text'])
        self.assertEqual(context['qualified_trends'][0]['id'],source['id'])
        self.assertEqual(len(context['qualified_trends']),1)
        self.assertNotIn('notes',context['qualified_trends'][0])
        self.assertNotIn('不启动额外付费生成',json.dumps(payload,ensure_ascii=False))
        self.assertIn('styles_ready=false is valid',payload['messages'][0]['content'])
        self.assertIn('exact source ID',payload['messages'][0]['content'])
        self.assertIn('static identity photo is expected',payload['messages'][0]['content'])
        self.assertIn('hold_reason',payload['response_format']['json_schema']['schema']['required'])
        schema=payload['response_format']['json_schema']['schema']['properties']
        self.assertEqual(schema['decision']['enum'],['render'])
        self.assertEqual(schema['trend_id']['enum'],[source['id']])
        self.assertEqual(schema['hold_reason']['enum'],[''])
        self.assertEqual(schema['shots']['items']['properties']['photo_id']['enum'],[photo()['id']])
        self.assertIn('Source clothing is observation data',payload['messages'][0]['content'])
        self.assertIn('For every new video',payload['messages'][0]['content'])
        self.assertIn('derived Seedream wardrobe reference supplies the final clothing',payload['messages'][0]['content'])
        self.assertIn('same original photo IDs',payload['messages'][0]['content'])
        self.assertIn('only on documented actions and the character name',payload['messages'][0]['content'])
        self.assertIn('invent fashion tags such as #CapeStyle',payload['messages'][0]['content'])
        self.assertNotIn('Preserve the approved character photo appearance',payload['messages'][0]['content'])
        self.assertEqual(payload['messages'][1]['content'][-1]['image_url']['url'],photo()['image_url'])
        # Reproduce the actual paid model's invented suit requirement: neither
        # local acceptance nor the Python defence may treat it as a legal hold.
        invented={'decision':'hold','hold_reason_code':'approved_styles_missing',
            'hold_reason':'The approved identity photo is styles_ready=false, but this trend requires the documented suit outfit and no transformation support is available in the supplied image set.'}
        with self.assertRaises(FilmPlanError) as caught:
            _post(WORKER+'accept',{'slate':slate,'response':json.dumps(invented)})
        self.assertEqual(caught.exception.code,'invalid_output')
        calls=[]
        with self.assertRaises(FilmPlanError) as caught:
            plan_film([source],[photo()],slot='source-test',api_key='fake-key',client=transport(invented,calls))
        self.assertEqual(caught.exception.code,'invalid_output')
        self.assertEqual(sum(url==OPENROUTER for url,_,_ in calls),1)

    def test_transient_validation_failure_reuses_the_paid_reply(self):
        calls = []
        normal = transport(decision(), calls)
        attempts = []
        def send(url, payload, key=None):
            if url == WORKER + 'accept':
                attempts.append(payload)
                if len(attempts) == 1:
                    raise FilmPlanError('planner_accept_unavailable', status=503)
            return normal(url, payload, key)
        plan_film([trend()], [photo()], slot='evening', api_key='fake-key', client=send)
        self.assertEqual([url for url, _, _ in calls].count(OPENROUTER), 1)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])

    def test_failed_provider_checkpoint_prevents_payment(self):
        calls = []
        def checkpoint():
            self.assertEqual([call[0] for call in calls], [WORKER + 'request'])
            raise OSError('unable to save reservation')
        with self.assertRaises(OSError):
            plan_film([trend()], [photo()], slot='evening', client=transport(decision(), calls),
                      api_key='fake-key', before_inference=checkpoint)
        self.assertEqual([call[0] for call in calls], [WORKER + 'request'])

    def test_modified_worker_message_never_reaches_openrouter(self):
        for tamper in ('model','url'):
            calls=[]
            def send(url, payload, key=None):
                r=transport(decision(),calls)(url,payload,key)
                if tamper == 'model': r['model']='other/model'
                else: r['messages'][1]['content'][1]['image_url']['url']='https://example.org/unapproved.jpg'
                return r
            with self.assertRaises(FilmPlanError):
                plan_film([trend()],[photo()],slot='evening',client=send,api_key='fake-key')
            self.assertEqual([c[0] for c in calls], [WORKER+'request'])

    def test_previously_used_trend_does_not_ask_model_again(self):
        with self.assertRaises(FilmPlanError) as caught:
            plan_film([trend()], [photo()], slot='next', prior_films=[{'source_id': trend()['id']}],
                      client=lambda _: self.fail('unexpected paid request'))
        self.assertEqual(caught.exception.code, 'waiting_trend')

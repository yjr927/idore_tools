"""Daily slots and consumed sources are shared by solo and duo production."""
import copy
from datetime import datetime
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from scripts import generation_policy as policy
from scripts import run_agent_motion as solo
from scripts import run_duo_motion as duo


def reference(index):
    ident = str(7700000000000000000 + index)
    return {'id': 'tiktok-' + ident, 'url': 'https://www.tiktok.com/@source/video/' + ident,
        'title': 'Two-person gesture dance', 'source_kind': 'chatgpt_work', 'original_watched': True,
        'participant_count': 2, 'material_group': 'male', 'kind': 'hands', 'transformation': 'none',
        'checks': {'solo': False, 'fixed_camera': True, 'repetitive': True},
        'motion_summary': 'Two dancers move their hands in time.',
        'recreation_notes': 'Both separate performers are visible in the fixed frame.',
        'last_seen_at': '2026-12-02T15:00:%02dZ' % index,
        'related_videos': [{'url': 'https://www.tiktok.com/@peer%s/video/%s' % (peer, 7800000000000000000 + peer),
            'same_pattern': True, 'original_watched': True, 'note': 'Both dancers repeat the same hand gesture.'}
            for peer in (1, 2)]}


class DuoSchedulingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.site = Path(self.tmp.name) / 'site'
        (self.site / 'data').mkdir(parents=True)
        (self.site / 'characters').mkdir()
        (self.site / 'data/generation-policy.json').write_text(json.dumps(dict(policy.DEFAULT, duo_generation_status='enabled')))
        self.cast = []
        for name in ('Matthew', 'Lumen'):
            raw = (name + ' verified original').encode()
            (self.site / ('characters/' + name + '.png')).write_bytes(raw)
            self.cast.append({'id': name.lower(), 'name': name, 'character_group': name,
                'image_url': 'https://raw.githubusercontent.com/yjr927/idore_tools/' + 'a'*40 + '/site/characters/' + name + '.png',
                'sha256': hashlib.sha256(raw).hexdigest(), 'cast_type': 'solo', 'material_group': 'male',
                'asset_kind': 'single_character', 'enabled': True, 'auto_match_eligible': True,
                'canonical_for_role': True, 'auto_match_blockers': []})
        self.document = {'items': []}
        self.discovery = {'videos': [reference(i) for i in range(1, 6)]}
        self.at = datetime.fromisoformat('2026-12-02T20:00:00-05:00')
        self.slots = solo.due_slots(self.at)
        self.gallery = []
        self.write_gallery()
        self.calls = []

    def write_gallery(self):
        (self.site / 'data/creations.json').write_text(json.dumps({'items': self.gallery}))

    def film(self, slot, key, method='duo_motion', source=None):
        digest = hashlib.sha256(key.encode()).hexdigest()
        return {'id': 'video-' + digest[:24], 'sha256': digest, 'kind': 'character',
            'video_path': 'generated/video-' + digest[:24] + '.mp4', 'sequence_slot': slot,
            'generation_method': method, 'generated_at': self.at.isoformat(), 'source_id': source,
            'trend_id': source}

    def complete_duo(self, document, source, cast, site, run, save, slot):
        self.calls.append((slot, source['id']))
        film = self.film(slot, 'duo-' + slot, source=source['id'])
        existing = next((r for r in document['items'] if r.get('generation_method') == 'duo_motion'
                         and r.get('sequence_slot') == slot and r.get('source_id') == source['id']), None)
        row = existing or {'generation_method':'duo_motion', 'sequence_slot':slot, 'source_id':source['id']}
        row.update(status='pending_review', video_path=film['video_path'])
        if existing is None:
            document['items'].append(row)
        self.gallery.append(film)
        self.write_gallery()
        return row

    def run_duos(self, producer=None):
        return duo.produce_due(self.document, self.cast, self.discovery, self.site, '123',
                               lambda doc: None, lambda: self.at, producer=producer or self.complete_duo)

    def test_existing_solo_and_new_duos_share_three_daily_slots(self):
        self.gallery = [self.film(self.slots[0], 'solo-one', method='agent_motion', source='already-solo')]
        self.write_gallery()
        self.assertEqual(self.run_duos(), 2)
        self.assertEqual([slot for slot, _ in self.calls], self.slots[1:])
        self.assertEqual(len(self.gallery), 3)
        self.assertIsNone(solo.next_slot(self.at, self.gallery, self.document['items']))
        solo_producer = Mock()
        self.assertEqual(solo.produce_due(self.document, self.cast, self.discovery, self.site, '123',
            lambda doc: None, lambda: self.at, producer=solo_producer), 0)
        solo_producer.assert_not_called()
        self.assertEqual(self.run_duos(), 0)

    def test_duos_use_only_slots_due_at_the_current_new_york_hour(self):
        for hour, expected in [(9, 1), (14, 2)]:
            with self.subTest(hour=hour):
                self.at = datetime.fromisoformat('2026-12-02T%02d:05:00-05:00' % hour)
                self.document, self.gallery, self.calls = {'items':[]}, [], []
                self.write_gallery()
                self.assertEqual(self.run_duos(), expected)
                self.assertEqual([slot for slot, _ in self.calls], solo.due_slots(self.at))

    def test_pending_duo_slot_is_never_given_to_solo_and_is_resumed_once(self):
        pending = {'generation_method': 'duo_motion', 'sequence_slot': self.slots[0],
                   'source_id': reference(1)['id'], 'source_snapshot':reference(1),
                   'remote_id': 'existing-remote', 'status': 'generating_video'}
        self.document['items'].append(pending)
        solo_calls = []
        def hold_solo(document, catalog, discovery, site, run, slot, save):
            solo_calls.append(slot)
            return False
        self.assertEqual(solo.produce_due(self.document, self.cast, self.discovery, self.site, '123',
            lambda doc: None, lambda: self.at, producer=hold_solo), 0)
        self.assertEqual(solo_calls, [self.slots[1]])
        producer = Mock(return_value=pending)
        self.assertEqual(self.run_duos(producer), 0)
        producer.assert_called_once()
        self.assertEqual(producer.call_args.args[-1], self.slots[0])
        self.assertEqual(producer.call_args.args[1]['id'], reference(1)['id'])

    def test_pending_without_remote_cannot_start_after_today_quota_is_full(self):
        self.gallery = [self.film(slot, slot, method='agent_motion' if i % 2 else 'duo_motion')
                        for i, slot in enumerate(self.slots)]
        self.write_gallery()
        self.document['items'].append({'generation_method': 'duo_motion', 'sequence_slot': '2026-12-01-evening',
            'source_id': reference(1)['id'], 'status': 'plan_ready', 'plan_reserved_at': 'already-planned'})
        producer = Mock(return_value={})
        self.assertEqual(self.run_duos(producer), 0)
        producer.assert_not_called()

    def test_existing_remote_is_recovered_once_after_quota_without_starting_any_new_slot(self):
        self.gallery = [self.film(slot, slot, method='agent_motion' if i % 2 else 'duo_motion')
                        for i, slot in enumerate(self.slots)]
        self.write_gallery()
        pending = {'generation_method': 'duo_motion', 'sequence_slot': '2026-12-01-evening',
                   'source_id': reference(1)['id'], 'source_snapshot':reference(1),
                   'remote_id': 'existing-remote', 'status': 'generating_video'}
        self.document['items'].append(pending)
        self.assertEqual(self.run_duos(), 1)
        self.assertEqual(self.calls, [('2026-12-01-evening', reference(1)['id'])])
        self.assertEqual(pending['remote_id'], 'existing-remote')
        self.assertEqual(pending['status'], 'pending_review')
        self.assertEqual(self.run_duos(), 0)

    def test_duo_does_not_take_a_solo_slot_with_a_paid_reservation(self):
        self.document['items'].append({'generation_method': 'agent_motion', 'sequence_slot': self.slots[0],
            'status': 'agent_planning', 'plan_reserved_at': 'already-submitted'})
        producer = Mock(return_value={})
        self.assertEqual(self.run_duos(producer), 0)
        producer.assert_not_called()

    def test_confirmed_solo_no_fit_releases_movie_slot_for_a_duo(self):
        self.at = datetime.fromisoformat('2026-12-02T09:05:00-05:00')
        rejected = {'generation_method':'agent_motion', 'sequence_slot':self.slots[0],
            'status':'needs_attention', 'error_code':'no_fit', 'plan_reserved_at':'model-returned-hold'}
        self.document['items'].append(rejected)
        self.assertEqual(self.run_duos(), 1)
        self.assertEqual([slot for slot, _ in self.calls], [self.slots[0]])
        self.assertEqual(rejected['status'], 'needs_attention')
        self.assertNotIn('remote_id', rejected)
        self.assertEqual(self.run_duos(), 0)

    def test_wardrobe_paid_claims_never_release_a_slot_or_enable_an_extractor_retry(self):
        for ledger in ({'wardrobe_reserved_at': 'paid-analysis'},
                       {'wardrobe_state': {'analysis': {'reserved_at': 'paid-analysis'}}},
                       {'wardrobe_state': {'images': {'matthew': {'reserved_at': 'paid-image'}}}}):
            with self.subTest(ledger=ledger):
                row = self.failed_motion(motion_revision='old-version', **ledger)
                self.assertFalse(duo.motion_failed_before_payment(row))
                self.assertTrue(duo.blocks_duo_slot(row))
                self.assertIsNone(duo.pending_duo({'items': [row]}))
                no_fit = dict(row, generation_method='agent_motion', error_code='no_fit')
                self.assertTrue(duo.blocks_duo_slot(no_fit))
                self.assertEqual(solo.next_slot(self.at, [], [no_fit]), self.slots[1])
                for status in ('analyzing_wardrobe', 'generating_wardrobe', 'wardrobe_ready'):
                    active = dict(row, status=status)
                    self.assertIs(duo.pending_duo({'items': [active]}), active)

    def failed_motion(self, **changes):
        return dict({'id': 'duo-' + self.slots[0], 'generation_method': 'duo_motion',
            'sequence_slot': self.slots[0], 'source_id': reference(5)['id'],
            'status': 'needs_attention', 'stage': 'motion', 'error_code': 'duo_no_clear_window',
            'motion_revision': duo.MOTION_REVISION}, **changes)

    def test_finalized_unpaid_motion_failure_yields_same_due_slot_to_another_source(self):
        self.at = datetime.fromisoformat('2026-12-02T09:05:00-05:00')
        rejected = self.failed_motion()
        original = copy.deepcopy(rejected)
        self.document['items'].append(rejected)
        self.assertTrue(duo.has_duo_inputs(self.document, self.cast, self.discovery, self.site, [], self.at))
        self.assertEqual(self.run_duos(), 1)
        self.assertEqual(self.calls, [(self.slots[0], reference(4)['id'])])
        self.assertEqual(rejected, original)
        self.assertEqual(len(self.document['items']), 2)
        self.assertEqual(self.run_duos(), 0)
        self.assertIsNone(solo.next_slot(self.at, self.gallery, self.document['items']))

    def test_failed_source_alone_cannot_be_retried_under_the_same_motion_revision(self):
        self.at = datetime.fromisoformat('2026-12-02T09:05:00-05:00')
        self.document['items'].append(self.failed_motion(error_code='duo_performer_tracking_lost'))
        self.discovery = {'videos': [reference(5)]}
        before = copy.deepcopy(self.document)
        self.assertFalse(duo.has_duo_inputs(self.document, self.cast, self.discovery, self.site, [], self.at))
        producer = Mock()
        self.assertEqual(self.run_duos(producer), 0)
        producer.assert_not_called()
        self.assertEqual(self.document, before)

    def test_later_revision_does_not_reopen_failed_source_after_its_slot_was_replaced(self):
        self.at = datetime.fromisoformat('2026-12-02T14:05:00-05:00')
        for replacement in ('duo_motion', 'agent_motion', 'archive_only'):
            with self.subTest(replacement=replacement):
                rejected = self.failed_motion(error_code='duo_no_clear_window', motion_revision='previous-version')
                self.document = {'items': [rejected]}
                self.gallery = [self.film(self.slots[0], 'replacement',
                    method='agent_motion' if replacement == 'archive_only' else replacement, source=reference(4)['id'])]
                if replacement != 'archive_only':
                    self.document['items'].append({'generation_method': replacement, 'sequence_slot': self.slots[0],
                        'source_id': reference(4)['id'], 'video_path': self.gallery[0]['video_path'], 'status': 'pending_review'})
                self.write_gallery()
                self.calls = []
                before = copy.deepcopy(rejected)
                self.assertIsNone(duo.pending_duo(self.document, self.gallery))
                self.assertEqual(self.run_duos(), 1)
                self.assertEqual(self.calls, [(self.slots[1], reference(3)['id'])])
                self.assertEqual(rejected, before)

    def test_only_known_motion_quality_failures_without_any_paid_checkpoint_yield_a_slot(self):
        self.at = datetime.fromisoformat('2026-12-02T09:05:00-05:00')
        variants = [{'error_code': 'duo_failed'}, {'error_code': 'provider_error'},
            {'error_code': 'required_cpu_dependencies_missing'}, {'stage': 'video'},
            {'plan_reserved_at': 'reserved'}, {'agent_plan': {'caption': 'saved'}},
            {'submission_reserved': True}, {'remote_id': 'existing'},
            {'video_path': 'generated/existing.mp4'}, {'archive_claim': {'sha256': '0' * 64}}]
        for changes in variants:
            with self.subTest(changes=changes):
                self.document = {'items': [self.failed_motion(**changes)]}
                before = copy.deepcopy(self.document)
                self.assertIsNone(solo.next_slot(self.at, [], self.document['items']))
                producer = Mock()
                self.assertEqual(self.run_duos(producer), 0)
                producer.assert_not_called()
                self.assertEqual(self.document, before)

    def test_production_exception_is_not_swallowed_to_start_another_source(self):
        self.at = datetime.fromisoformat('2026-12-02T09:05:00-05:00')
        error = RuntimeError('Unexpected production failure')
        producer = Mock(side_effect=error)
        with self.assertRaises(RuntimeError) as caught:
            self.run_duos(producer)
        self.assertIs(caught.exception, error)
        producer.assert_called_once()

    def test_uncertain_solo_or_any_existing_video_submission_keeps_its_slot(self):
        self.at = datetime.fromisoformat('2026-12-02T09:05:00-05:00')
        base = {'generation_method':'agent_motion', 'sequence_slot':self.slots[0],
                'status':'needs_attention', 'error_code':'submission_uncertain', 'plan_reserved_at':'reserved'}
        for change in ({}, {'error_code':'invalid_output'}, {'error_code':'provider_error'},
                       {'error_code':'no_fit', 'submission_reserved':True},
                       {'error_code':'no_fit', 'remote_id':'existing-remote'}):
            with self.subTest(change=change):
                self.document = {'items':[dict(base, **change)]}
                producer = Mock(return_value={})
                self.assertEqual(self.run_duos(producer), 0)
                producer.assert_not_called()

    def test_existing_remote_recovery_uses_saved_source_when_discovery_changes(self):
        original = reference(1)
        pending = {'generation_method':'duo_motion', 'sequence_slot':self.slots[0],
                   'source_id':original['id'], 'source_snapshot':copy.deepcopy(original),
                   'remote_id':'existing-remote', 'status':'generating_video'}
        self.document['items'].append(pending)
        self.discovery = {'videos':[]}
        producer = Mock(return_value=pending)
        self.assertEqual(self.run_duos(producer), 0)
        producer.assert_called_once()
        self.assertEqual(producer.call_args.args[1], original)

    def test_used_sources_and_paid_reservations_are_not_selected_twice(self):
        videos = self.discovery['videos']
        films = [self.film(self.slots[0], 'existing', source=videos[0]['id'])]
        rows = [{'generation_method':'duo_motion', 'source_id':videos[1]['id'], 'status':'needs_attention'},
                {'generation_method':'agent_motion', 'source_id':videos[2]['id'], 'plan_reserved_at':'reserved'},
                {'generation_method':'character_remake', 'trend_id':videos[3]['id'], 'remote_id':'existing'}]
        self.assertEqual([s['id'] for s in duo.duo_sources(self.discovery, films, rows)], [videos[4]['id']])

    def test_legacy_unspecified_group_and_three_people_never_become_duo_sources(self):
        variants = []
        for change in ({'participant_count':None}, {'participant_count':3}, {'kind':'pov'},
                       {'original_watched':False}, {'related_videos':[]}):
            variants.append(dict(reference(1), **change))
        self.assertEqual(duo.duo_sources({'videos':variants}, [], []), [])


if __name__ == '__main__':
    unittest.main()

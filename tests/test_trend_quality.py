import unittest

from scripts.trend_quality import collection_eligible, participant_count


def observation(**changes):
    return {'original_watched': True, 'material_group': 'male', 'kind': 'hands',
            'checks': {'solo': True, 'fixed_camera': True}, **changes}


class CollectionScopeTests(unittest.TestCase):
    def test_newer_classification_supplies_count_without_rewriting_original_checks(self):
        row = observation(checks={'solo': False}, last_seen_at='2026-12-01T15:00:00Z')
        review = {'observed_at': '2026-12-02T10:00:00-05:00', 'original_watched': True,
                  'subject_group': 'group', 'participant_count': 2, 'material_group': 'unknown'}
        row['material_classification'] = review
        self.assertEqual(participant_count(row), 2)
        self.assertTrue(collection_eligible(row))
        self.assertNotIn('participant_count', row)
        self.assertFalse(row['checks']['solo'])
        for count in (3, None):
            review['participant_count'] = count
            self.assertEqual(participant_count(row), count)
            self.assertFalse(collection_eligible(row))
        review.update(participant_count=1, subject_group='solo', material_group='male')
        self.assertEqual(participant_count(row), 1)
        self.assertTrue(collection_eligible(row))
        self.assertFalse(row['checks']['solo'])

    def test_count_precedence_uses_complete_newest_observation_not_stale_fields(self):
        review = {'observed_at': '2026-12-02T15:00:00Z', 'original_watched': True,
                  'subject_group': 'group', 'participant_count': 2, 'material_group': 'unknown'}
        row = observation(checks={'solo': False}, participant_count=3,
                          last_seen_at='2026-12-03T15:00:00Z', material_classification=review)
        self.assertEqual(participant_count(row), 3)
        row['observations'] = [dict(observation(checks={'solo': False}), observed_at='2026-12-03T15:00:00Z')]
        self.assertIsNone(participant_count(row))
        row['observations'][0]['observed_at'] = '2026-12-01T15:00:00Z'
        self.assertEqual(participant_count(row), 2)
        review.update(subject_group='solo', participant_count=2)
        self.assertIsNone(participant_count(row))
        review.update(subject_group='group', participant_count=True)
        self.assertIsNone(participant_count(row))
        review.update(participant_count=2, original_watched=False)
        self.assertIsNone(participant_count(row))

    def test_current_role_classification_controls_solo_scope_without_changing_source(self):
        row = observation(last_seen_at='2026-12-01T15:00:00Z', material_classification={
            'observed_at': '2026-12-02T15:00:00Z', 'original_watched': True,
            'subject_group': 'solo', 'participant_count': 1, 'material_group': 'female'})
        self.assertFalse(collection_eligible(row))
        self.assertEqual(row['material_group'], 'male')
        row['last_seen_at'] = '2026-12-03T15:00:00Z'
        self.assertTrue(collection_eligible(row))

    def test_legacy_solo_is_explicit_one_but_legacy_group_is_not_explicit_two(self):
        self.assertEqual(participant_count(observation()), 1)
        group = observation(checks={'solo': False})
        self.assertIsNone(participant_count(group))
        self.assertFalse(collection_eligible(group))
        self.assertEqual(participant_count(dict(group, participant_count=2)), 2)
        self.assertEqual(participant_count(dict(group, participant_count=3)), 3)
        self.assertTrue(collection_eligible(dict(group, participant_count=2)))
        self.assertFalse(collection_eligible(dict(group, participant_count=3)))

    def test_scope_uses_role_suitability_for_solo_and_editorial_casting_for_duo(self):
        for group in ('male', 'female', 'mixed', 'unknown'):
            with self.subTest(group=group):
                self.assertEqual(collection_eligible(observation(material_group=group)), group == 'male')
                duo = observation(material_group=group, checks={'solo': False}, participant_count=2)
                self.assertTrue(collection_eligible(duo))
                self.assertFalse(collection_eligible(dict(duo, kind='transition')))
        self.assertTrue(collection_eligible(observation(kind='transition')))
        self.assertFalse(collection_eligible(observation(kind='pov')))

    def test_unwatched_missing_contradictory_and_invalid_counts_fail_closed(self):
        for row in (None, {}, observation(original_watched=False), observation(checks=None),
                    observation(checks={'solo': None}), observation(participant_count=2),
                    observation(participant_count='1'), observation(participant_count=True),
                    observation(checks={'solo': False}, participant_count=1),
                    observation(checks={'solo': False}, participant_count=21)):
            with self.subTest(row=row):
                self.assertIsNone(participant_count(row))
                self.assertFalse(collection_eligible(row))


if __name__ == '__main__':
    unittest.main()

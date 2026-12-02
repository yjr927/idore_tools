import unittest

from scripts.trend_quality import collection_eligible, participant_count


def observation(**changes):
    return {'original_watched': True, 'material_group': 'male', 'kind': 'hands',
            'checks': {'solo': True, 'fixed_camera': True}, **changes}


class CollectionScopeTests(unittest.TestCase):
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

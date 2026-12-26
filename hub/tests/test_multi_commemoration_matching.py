"""Tests for multi-commemoration feast reference matching."""
from datetime import date
from unittest.mock import patch, mock_open
import json

from django.conf import settings
from django.test import TestCase

from hub.models import Church, Day, Feast
from hub.services import feast_service
from hub.services.llm_service import _find_all_matching_feasts


class FindAllMatchingFeastsTests(TestCase):
    """Unit tests for _find_all_matching_feasts function."""

    def setUp(self):
        self.church = Church.objects.get(pk=Church.get_default_pk())
        self.test_date = date(2025, 1, 21)
        self.day = Day.objects.create(date=self.test_date, church=self.church)

    def _create_mock_feasts_data(self, feasts_list):
        """Helper to create mock feasts.json data."""
        mock_data = json.dumps(feasts_list)
        return mock_open(read_data=mock_data)

    @patch('os.path.exists', return_value=True)
    @patch('builtins.open', new_callable=mock_open, read_data='[]')
    def test_returns_empty_list_when_no_matches(self, mock_file, mock_exists):
        """Test returns empty list when no matches found."""
        feast = Feast.objects.create(
            church=self.day.church,
            name="NonExistent Feast",
        )

        matches = _find_all_matching_feasts(feast)

        self.assertEqual(len(matches), 0)
        self.assertIsInstance(matches, list)

    @patch('os.path.exists', return_value=True)
    def test_returns_single_match_as_list(self, mock_exists):
        """Test returns single match as a list with one element."""
        feasts_data = [
            {
                "name": "Saint Gregory the Illuminator",
                "description": "The patron saint and first official head of the Armenian Apostolic Church.",
                "month": "January",
                "day": "21"
            }
        ]

        with patch('builtins.open', self._create_mock_feasts_data(feasts_data)):
            feast = Feast.objects.create(
                church=self.day.church,
                name="St. Gregory the Illuminator",
            )

            matches = _find_all_matching_feasts(feast)

            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0]['name'], "Saint Gregory the Illuminator")

    @patch('os.path.exists', return_value=True)
    def test_returns_multiple_matches_above_threshold(self, mock_exists):
        """Test returns all matches above similarity threshold."""
        feasts_data = [
            {
                "name": "Saint Gregory the Illuminator",
                "description": "The patron saint and first official head of the Armenian Apostolic Church.",
                "month": "January",
                "day": "21"
            },
            {
                "name": "Commemoration of Saint Gregory",
                "description": "A celebration of Saint Gregory's life and teachings.",
                "month": "January",
                "day": "21"
            },
            {
                "name": "Unrelated Feast",
                "description": "This should not match.",
                "month": "March",
                "day": "15"
            }
        ]

        with patch('builtins.open', self._create_mock_feasts_data(feasts_data)):
            feast = Feast.objects.create(
                church=self.day.church,
                name="Saint Gregory",
            )

            matches = _find_all_matching_feasts(feast)

            # Should match the first two but not the third
            self.assertGreaterEqual(len(matches), 2)
            self.assertTrue(any("Gregory" in m['name'] for m in matches))
            self.assertFalse(any("Unrelated" in m['name'] for m in matches))

    @patch('os.path.exists', return_value=True)
    def test_sorts_by_similarity_score_descending(self, mock_exists):
        """Test results are sorted by similarity score (best match first)."""
        feasts_data = [
            {
                "name": "Saint Gregory Feast",
                "description": "Less specific match.",
                "month": "January",
                "day": "21"
            },
            {
                "name": "Saint Gregory the Illuminator",
                "description": "Exact match.",
                "month": "January",
                "day": "21"
            },
            {
                "name": "Gregory's Day",
                "description": "Shorter match.",
                "month": "January",
                "day": "21"
            }
        ]

        with patch('builtins.open', self._create_mock_feasts_data(feasts_data)):
            feast = Feast.objects.create(
                church=self.day.church,
                name="Saint Gregory the Illuminator",
            )

            matches = _find_all_matching_feasts(feast)

            # The best match should be first
            if len(matches) > 0:
                self.assertEqual(matches[0]['name'], "Saint Gregory the Illuminator")

    @patch('os.path.exists', return_value=True)
    def test_limits_to_max_commemorations(self, mock_exists):
        """Test limits results to MAX_COMMEMORATIONS_IN_CONTEXT."""
        # Create 10 similar feasts (more than MAX_COMMEMORATIONS_IN_CONTEXT = 5)
        feasts_data = [
            {
                "name": f"Saint Gregory Commemoration {i}",
                "description": "A Gregory commemoration.",
                "month": "January",
                "day": "21"
            }
            for i in range(10)
        ]

        with patch('builtins.open', self._create_mock_feasts_data(feasts_data)):
            feast = Feast.objects.create(
                church=self.day.church,
                name="Saint Gregory",
            )

            matches = _find_all_matching_feasts(feast)

            # Should be limited to 5
            self.assertLessEqual(len(matches), 5)

    @patch('os.path.exists', return_value=True)
    def test_date_boost_increases_score(self, mock_exists):
        """Test date matching increases score and prioritizes matches."""
        feasts_data = [
            {
                "name": "Saint Gregory",
                "description": "Same date.",
                "month": "January",
                "day": "21"
            },
            {
                "name": "Saint Gregory",
                "description": "Different date.",
                "month": "March",
                "day": "15"
            }
        ]

        with patch('builtins.open', self._create_mock_feasts_data(feasts_data)):
            feast = Feast.objects.create(
                church=self.day.church,
                name="Saint Gregory",
            )

            matches = _find_all_matching_feasts(feast)

            # The date-matching entry should be first
            if len(matches) > 0:
                self.assertEqual(matches[0]['month'], "January")
                self.assertEqual(matches[0]['day'], "21")

    @patch('os.path.exists', return_value=True)
    def test_works_without_date(self, mock_exists):
        """Test matching works for moveable feasts without fixed dates."""
        feasts_data = [
            {
                "name": "Feast of the Resurrection",
                "description": "Easter Sunday.",
                "month": "April",
                "day": "20"
            }
        ]

        with patch('builtins.open', self._create_mock_feasts_data(feasts_data)):
            # Create feast without associating it with a Day (moveable feast)
            feast = Feast(
                name="Feast of the Resurrection",
            )
            # Don't save to DB, just test matching logic

            matches = _find_all_matching_feasts(feast)

            # Should still find match based on name alone
            self.assertGreater(len(matches), 0)
            self.assertEqual(matches[0]['name'], "Feast of the Resurrection")

    @patch('os.path.exists', return_value=True)
    def test_armenian_name_matching(self, mock_exists):
        """Test matching works with Armenian feast names."""
        feasts_data = [
            {
                "name": "Սուրբ Գրիգոր Լուսավորիչ",
                "description": "Saint Gregory the Illuminator in Armenian.",
                "month": "January",
                "day": "21"
            }
        ]

        with patch('builtins.open', self._create_mock_feasts_data(feasts_data)):
            feast = Feast.objects.create(
                church=self.day.church,
                name="Saint Gregory the Illuminator",
            )
            feast.name_hy = "Սուրբ Գրիգոր Լուսավորիչ"
            feast.save(update_fields=['i18n'])

            matches = _find_all_matching_feasts(feast)

            # Should match based on Armenian name
            self.assertGreater(len(matches), 0)
            self.assertEqual(matches[0]['name'], "Սուրբ Գրիգոր Լուսավորիչ")

    @patch('os.path.exists', return_value=True)
    def test_filters_below_threshold(self, mock_exists):
        """Test filters out matches below MIN_MULTI_FEAST_SIMILARITY threshold (0.33)."""
        feasts_data = [
            {
                "name": "Saint Gregory the Illuminator",
                "description": "High similarity match.",
                "month": "January",
                "day": "21"
            },
            {
                "name": "Completely Unrelated Feast Day",
                "description": "Should be filtered out - similarity too low even with date boost.",
                "month": "March",  # Different date to avoid date boost pushing it over threshold
                "day": "15"
            }
        ]

        with patch('builtins.open', self._create_mock_feasts_data(feasts_data)):
            feast = Feast.objects.create(
                church=self.day.church,
                name="Saint Gregory",
            )

            matches = _find_all_matching_feasts(feast)

            # Should only include Gregory-related matches
            for match in matches:
                self.assertIn("Gregory", match['name'])

    @patch('os.path.exists', return_value=False)
    def test_handles_missing_feasts_file(self, mock_exists):
        """Test handles missing feasts.json file gracefully."""
        feast = Feast.objects.create(
            church=self.day.church,
            name="Test Feast",
        )

        matches = _find_all_matching_feasts(feast)

        self.assertEqual(len(matches), 0)

    @patch('os.path.exists', return_value=True)
    @patch('builtins.open', side_effect=IOError("File read error"))
    def test_handles_file_read_error(self, mock_file, mock_exists):
        """Test handles file read errors gracefully."""
        feast = Feast.objects.create(
            church=self.day.church,
            name="Test Feast",
        )

        matches = _find_all_matching_feasts(feast)

        self.assertEqual(len(matches), 0)


@patch('hub.services.llm_service._llm_filter_feast_matches')
class ObservanceIdMatchingTests(TestCase):
    """A reference's observance_id is an exact match, tried before names."""

    def setUp(self):
        self.church = Church.objects.get(pk=Church.get_default_pk())

    def _feast(self, name, observance_id=None):
        # Unsaved: the matcher only reads fields, and saving would schedule enrichment tasks.
        return Feast(church=self.church, name=name, observance_id=observance_id)

    def _match(self, feast, references):
        with patch('os.path.exists', return_value=True), \
                patch('builtins.open', mock_open(read_data=json.dumps(references))):
            return _find_all_matching_feasts(feast)

    def test_holy_church_days_select_canonical_reference(self, mock_filter):
        """Real engine, real feasts.json: each of the three days gets its own reference alone."""
        for day in (date(2026, 9, 15), date(2026, 9, 16), date(2026, 9, 17)):
            with self.subTest(day=day):
                served = feast_service.get_feast_for_date(day, self.church)
                self.assertEqual(
                    [f['observance_id'] for f in served], ['feast_of_the_holy_church']
                )

                matches = _find_all_matching_feasts(
                    self._feast(served[0]['name'], served[0]['observance_id'])
                )

                # Not Green Sunday, Etchmiadzin, or the New Holy Church feast.
                self.assertEqual([m['name'] for m in matches], ['Feast of the Holy Church'])
        mock_filter.assert_not_called()

    def test_id_match_beats_a_perfect_name_match(self, mock_filter):
        matches = self._match(self._feast('Feast of the Holy Church', 'the_id'), [
            {'name': 'Feast of the Holy Church'},
            {'name': 'Feast of the Holy Church', 'observance_id': 'the_id_but_longer'},
            {'name': 'Zzz', 'observance_id': 'the_id'},
        ])

        self.assertEqual([m['name'] for m in matches], ['Zzz'])
        mock_filter.assert_not_called()

    def test_all_references_sharing_the_id_are_returned_up_to_the_cap(self, mock_filter):
        references = [{'name': f'Saint {i}', 'observance_id': 'the_id'} for i in range(7)]

        matches = self._match(self._feast('Combined feast', 'the_id'), references)

        self.assertEqual(matches, references[:5])

    def test_falls_back_to_names_when_no_reference_has_the_id(self, mock_filter):
        mock_filter.side_effect = lambda feast, candidates: candidates
        untagged = {'name': 'Saint Gregory the Illuminator'}
        other = {'name': 'Zzz', 'observance_id': 'other_id'}

        matches = self._match(self._feast('St. Gregory the Illuminator', 'the_id'), [other, untagged])

        self.assertEqual(matches, [untagged])
        mock_filter.assert_called_once()

    def test_feast_without_an_id_matches_by_name(self, mock_filter):
        """A missing id on both sides is not a match."""
        mock_filter.side_effect = lambda feast, candidates: candidates
        gregory = {'name': 'Saint Gregory the Illuminator', 'observance_id': 'the_id'}

        for blank in (None, ''):
            with self.subTest(observance_id=blank):
                matches = self._match(
                    self._feast('St. Gregory the Illuminator', blank),
                    [{'name': 'Zzz'}, {'name': 'Zzz', 'observance_id': blank}, gregory],
                )
                self.assertEqual(matches, [gregory])
        self.assertEqual(mock_filter.call_count, 2)

    def test_reference_ids_are_published_commemorations(self, mock_filter):
        """A typo in feasts.json would otherwise fall back to fuzzy matching unnoticed."""
        with open(settings.BASE_DIR / 'data' / 'feasts.json', encoding='utf-8') as f:
            ids = {e['observance_id'] for e in json.load(f) if 'observance_id' in e}

        self.assertIn('feast_of_the_holy_church', ids)
        self.assertEqual(ids - feast_service._catalog().commemoration_ids, set())

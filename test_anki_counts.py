import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from anki_counts import (
    aggregate_reviews,
    build_study_exports,
    study_day_for_timestamp,
    study_day_start,
    write_json_if_changed,
)


EASTERN = ZoneInfo("America/New_York")
DECKS = [(10, "Mandarin"), (11, "Mandarin::Vocabulary"), (20, "Internal Medicine")]


def timestamp_ms(value):
    return int(value.timestamp() * 1000)


def aggregate(reviews, first_day, last_day, rollover=4):
    return aggregate_reviews(
        reviews, DECKS, EASTERN, rollover, first_day, last_day
    )


class StudyCountTests(unittest.TestCase):
    def test_repeated_learning_answers_count_once_as_a_studied_card(self):
        reviewed_at = datetime(2026, 12, 8, 10, tzinfo=EASTERN)
        day = date(2026, 12, 8)
        result = aggregate(
            [
                (timestamp_ms(reviewed_at), 123, 0, 11, 0),
                (timestamp_ms(reviewed_at) + 1, 123, 0, 11, 0),
                (timestamp_ms(reviewed_at) + 2, 123, 2, 11, 0),
            ],
            day,
            day,
        )
        self.assertEqual(
            result[day.isoformat()][0]["cards_studied"], 1
        )
        self.assertEqual(result[day.isoformat()][0]["answers"], 3)

    def test_same_card_studied_on_different_days_counts_each_day(self):
        first = datetime(2026, 12, 8, 10, tzinfo=EASTERN)
        second = datetime(2026, 12, 9, 10, tzinfo=EASTERN)
        result = aggregate(
            [
                (timestamp_ms(first), 123, 1, 11, 0),
                (timestamp_ms(second), 123, 1, 11, 0),
            ],
            date(2026, 12, 8),
            date(2026, 12, 9),
        )
        self.assertEqual(result["2026-12-08"][0]["cards_studied"], 1)
        self.assertEqual(result["2026-12-09"][0]["cards_studied"], 1)

    def test_rollover_and_daylight_saving_boundaries_use_eastern_local_time(self):
        self.assertEqual(
            study_day_for_timestamp(
                timestamp_ms(datetime(2026, 3, 8, 7, 59, tzinfo=ZoneInfo("UTC"))),
                EASTERN,
                4,
            ),
            date(2026, 3, 7),
        )
        self.assertEqual(
            study_day_for_timestamp(
                timestamp_ms(datetime(2026, 3, 8, 8, 0, tzinfo=ZoneInfo("UTC"))),
                EASTERN,
                4,
            ),
            date(2026, 3, 8),
        )
        spring_duration = (
            study_day_start(date(2026, 3, 8), EASTERN, 4).timestamp()
            - study_day_start(date(2026, 3, 7), EASTERN, 4).timestamp()
        )
        self.assertEqual(spring_duration, 23 * 60 * 60)
        two_am_rollover = study_day_start(date(2026, 3, 8), EASTERN, 2)
        self.assertEqual(two_am_rollover.hour, 3)
        self.assertEqual(two_am_rollover.utcoffset().total_seconds(), -4 * 60 * 60)

        self.assertEqual(
            study_day_for_timestamp(
                timestamp_ms(datetime(2026, 11, 1, 8, 59, tzinfo=ZoneInfo("UTC"))),
                EASTERN,
                4,
            ),
            date(2026, 10, 31),
        )
        self.assertEqual(
            study_day_for_timestamp(
                timestamp_ms(datetime(2026, 11, 1, 9, 0, tzinfo=ZoneInfo("UTC"))),
                EASTERN,
                4,
            ),
            date(2026, 11, 1),
        )
        fall_duration = (
            study_day_start(date(2026, 11, 1), EASTERN, 4).timestamp()
            - study_day_start(date(2026, 10, 31), EASTERN, 4).timestamp()
        )
        self.assertEqual(fall_duration, 25 * 60 * 60)

    def test_cram_answers_count_and_manual_reschedules_are_excluded(self):
        day = date(2026, 12, 8)
        reviewed_at = timestamp_ms(datetime(2026, 12, 8, 10, tzinfo=EASTERN))
        result = aggregate(
            [
                (reviewed_at, 123, 3, 11, 0),
                (reviewed_at + 1, 124, 4, 11, 0),
                (reviewed_at + 2, 123, 3, 11, 0),
            ],
            day,
            day,
        )
        self.assertEqual(result[day.isoformat()][0]["cards_studied"], 1)
        self.assertEqual(result[day.isoformat()][0]["answers"], 2)

    def test_nested_deck_activity_uses_top_level_deck_id(self):
        day = date(2026, 12, 8)
        reviewed_at = timestamp_ms(datetime(2026, 12, 8, 10, tzinfo=EASTERN))
        result = aggregate(
            [
                (reviewed_at, 123, 0, 11, 0),
                (reviewed_at + 1, 456, 1, 20, 0),
            ],
            day,
            day,
        )
        self.assertEqual(
            result[day.isoformat()],
            [
                {
                    "deck_id": 10,
                    "name": "Mandarin",
                    "cards_studied": 1,
                    "answers": 1,
                },
                {
                    "deck_id": 20,
                    "name": "Internal Medicine",
                    "cards_studied": 1,
                    "answers": 1,
                },
            ],
        )

    def test_database_hierarchy_groups_nested_decks_and_preserves_literal_colons(self):
        day = date(2026, 12, 8)
        reviewed_at = timestamp_ms(datetime(2026, 12, 8, 10, tzinfo=EASTERN))
        database_decks = [
            (10, "Mandarin"),
            (11, "Mandarin\x1fVocabulary"),
            (12, "Mandarin\x1fVocabulary\x1fVerbs"),
            (20, "Mandarin: Vocabulary"),
            (21, "Mandarin: Vocabulary\x1fAudio"),
        ]
        reviews = [
            (reviewed_at, 101, 0, 11, 0),
            (reviewed_at + 1, 102, 1, 12, 0),
            (reviewed_at + 2, 103, 2, 21, 0),
            (reviewed_at + 3, 104, 0, 12, 0),
        ]

        grouped = aggregate_reviews(
            reviews, database_decks, EASTERN, 4, day, day
        )[day.isoformat()]

        self.assertEqual(
            grouped,
            [
                {
                    "deck_id": 10,
                    "name": "Mandarin",
                    "cards_studied": 3,
                    "answers": 3,
                },
                {
                    "deck_id": 20,
                    "name": "Mandarin: Vocabulary",
                    "cards_studied": 1,
                    "answers": 1,
                },
            ],
        )
        self.assertEqual(sum(deck["cards_studied"] for deck in grouped), 4)
        self.assertEqual(sum(deck["answers"] for deck in grouped), len(reviews))

    def test_study_history_change_rewrites_export_when_due_counts_are_unchanged(self):
        original = {
            "new": 1,
            "learn": 2,
            "review": 3,
            "total_due": 6,
            "decks": [],
            "study_history": {"days": [{"date": "2026-12-08", "decks": []}]},
            "updated": "old",
        }
        changed = dict(original)
        changed.pop("updated")
        changed["study_history"] = {
            "days": [{"date": "2026-12-08", "decks": [{"answers": 1}]}]
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "counts.json"
            path.write_text(json.dumps(original))
            self.assertTrue(write_json_if_changed(path, changed, "updated"))
            output = json.loads(path.read_text())
            self.assertEqual(output["total_due"], 6)
            self.assertEqual(output["study_history"], changed["study_history"])

    def test_exports_retain_90_days_and_report_latest_14_for_every_deck(self):
        study_time = datetime(2026, 12, 9, 9, tzinfo=EASTERN)

        class FakeDb:
            def all(self, query, *args):
                if query == "select id, name from decks":
                    return DECKS
                self.review_query = query
                self.query_args = args
                return [(timestamp_ms(study_time), 123, 0, 11, 0)]

        class FakeCollection:
            def __init__(self):
                self.db = FakeDb()

            def get_config(self, key, default):
                self.asserted_config_key = key
                return 4

        collection = FakeCollection()
        history, report = build_study_exports(
            collection, datetime(2026, 12, 9, 10, tzinfo=EASTERN)
        )
        self.assertEqual(history["version"], 1)
        self.assertEqual(len(history["days"]), 90)
        self.assertEqual(len(report["days"]), 14)
        self.assertEqual(report["latest_study_day"], "2026-12-09")
        self.assertEqual(
            [deck["name"] for deck in report["days"][-1]["decks"]],
            ["Mandarin", "Internal Medicine"],
        )
        self.assertEqual(report["days"][-1]["decks"][0]["cards_studied"], 1)
        self.assertIn("r.type in (0, 1, 2, 3)", collection.db.review_query)


if __name__ == "__main__":
    unittest.main()

import asyncio
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from question_counts import (
    EASTERN,
    SCHEDULE_UTC_TIMES,
    amboss_metric_change,
    extract_amboss_activity,
    extract_amboss_count,
    local_schedule_targets,
    main,
    extract_mksap_completed_count,
    login_failure_reason,
    record_counts,
    wait_for_scheduled_window,
    fetch_provider,
)


class QuestionCountParsingTests(unittest.TestCase):
    def test_schedule_crons_stay_near_local_targets_in_standard_and_daylight_time(self) -> None:
        for day in (
            datetime(2026, 1, 15, 12, tzinfo=EASTERN),
            datetime(2026, 7, 15, 12, tzinfo=EASTERN),
        ):
            for target in local_schedule_targets(day):
                utc_target = target.astimezone(timezone.utc)
                candidates = [
                    datetime.combine(
                        utc_target.date() + timedelta(days=day_offset),
                        datetime.min.time(),
                        tzinfo=timezone.utc,
                    ).replace(hour=hour, minute=minute)
                    for day_offset in (-1, 0, 1)
                    for hour, minute in SCHEDULE_UTC_TIMES
                ]
                self.assertLessEqual(
                    min(abs((candidate - utc_target).total_seconds()) for candidate in candidates),
                    30 * 60,
                )
            self.assertEqual([target.hour for target in local_schedule_targets(day)], [9, 12, 18, 23])

    def test_workflow_uses_the_tested_utc_schedule(self) -> None:
        workflow = Path(__file__).parent / ".github/workflows/question-counts.yml"
        schedule_lines = [
            line for line in workflow.read_text().splitlines()
            if re.match(r"\s+- cron:", line)
        ]
        cron_values = [re.search(r'"([^"]+)"', line).group(1) for line in schedule_lines]
        self.assertEqual(
            cron_values,
            ["30 13 * * *", "30 16 * * *", "30 22 * * *", "30 3 * * *"],
        )

    def test_delayed_scheduled_and_manual_invocations_are_not_time_gated(self) -> None:
        delayed = datetime(2026, 12, 9, 15, tzinfo=EASTERN)
        with patch("question_counts.time.sleep") as sleep:
            wait_for_scheduled_window(delayed)
            sleep.assert_not_called()

            with patch("question_counts.asyncio.run") as run:
                with patch("question_counts.scrape", new=lambda: None):
                    with patch("sys.argv", ["question_counts.py"]):
                        main()
                run.assert_called_once()

            with patch("question_counts.asyncio.run") as run:
                with patch("question_counts.scrape", new=lambda: None):
                    with patch("sys.argv", ["question_counts.py", "--scheduled"]):
                        main()
                run.assert_called_once()

    def test_extract_mksap_completed_count_handles_live_text_variants(self) -> None:
        self.assertEqual(extract_mksap_completed_count("56 Completed QuestionsReview"), 56)
        self.assertEqual(
            extract_mksap_completed_count("Your progress: 56 completed questions"), 56
        )
        self.assertEqual(extract_mksap_completed_count("Questions answered 56 out of 200"), 56)

    def test_extract_amboss_count_handles_analysis_text(self) -> None:
        text = (
            "Your performance analysis for Cardiology\n"
            "Questions answered 56 out of 200\n"
            "Additional page content that must not become part of the bank name"
        )
        bank, count = extract_amboss_count(text)
        self.assertEqual(bank, "Cardiology")
        self.assertEqual(count, 56)

    def test_amboss_attempts_and_unique_questions_are_distinct(self) -> None:
        activity = extract_amboss_activity(
            "Your performance analysis for Internal Medicine\n"
            "Overall you answered 108 attempts across 99 unique questions."
        )
        self.assertEqual(activity["count"], 108)
        self.assertEqual(activity["metric"], "answer_attempts")
        self.assertEqual(activity["attempts"], 108)
        self.assertEqual(activity["unique_questions"], 99)

        fallback = extract_amboss_activity(
            "Your performance analysis for Cardiology\nQuestions answered 56 out of 200"
        )
        self.assertEqual(fallback["metric"], "displayed_questions_answered_unspecified")
        self.assertIsNone(fallback["attempts"])
        self.assertIsNone(fallback["unique_questions"])

    def test_extract_amboss_count_uses_attempts_not_unique_questions(self) -> None:
        text = (
            "Your performance analysis for Cardiology\n"
            "Overall you answered 108 attempts across 99 unique questions."
        )
        bank, count = extract_amboss_count(text)
        self.assertEqual(bank, "Cardiology")
        self.assertEqual(count, 108)

    def test_login_failure_reason_detects_real_auth_blockers(self) -> None:
        self.assertIn("rejected the submitted credentials", login_failure_reason("Invalid password", "AMBOSS"))
        self.assertIn("rejected the submitted credentials", login_failure_reason("Your username or password is incorrect.", "MKSAP"))
        self.assertIn("second-factor", login_failure_reason("We need your verification code", "AMBOSS"))
        self.assertIsNone(login_failure_reason("Welcome back", "AMBOSS"))
        self.assertIsNone(login_failure_reason("Login page with A Robust Question Bank", "MKSAP"))

    def test_repeated_unchanged_snapshot_overwrites_same_fetch_date_only(self) -> None:
        first_fetch = datetime(2026, 12, 8, 15, tzinfo=timezone.utc)
        second_fetch = first_fetch + timedelta(hours=4)
        with tempfile.TemporaryDirectory() as tmp:
            counts_path = Path(tmp) / "question_counts.json"
            metadata_path = Path(tmp) / "question_counts_metadata.json"
            first = record_counts(111, None, first_fetch, counts_path, metadata_path)
            original_counts = counts_path.read_text()
            second = record_counts(111, None, second_fetch, counts_path, metadata_path)

            self.assertEqual(first, (True, True))
            self.assertEqual(second, (False, True))
            counts = json.loads(counts_path.read_text())
            self.assertEqual(len(counts["mksap"]), 1)
            self.assertEqual(counts["mksap"]["2026-12-08"], 111)
            self.assertEqual(counts_path.read_text(), original_counts)
            metadata = json.loads(metadata_path.read_text())
            self.assertEqual(
                metadata["providers"]["mksap"]["last_fetched_at"],
                second_fetch.isoformat(timespec="seconds"),
            )
            self.assertNotIn(
                "historical_metric_continuity", metadata["providers"]["mksap"]
            )

    def test_amboss_metric_change_is_reported_without_mixing_cumulative_series(self) -> None:
        activity = {
            "bank": "Cardiology",
            "count": 228,
            "metric": "displayed_questions_answered_unspecified",
            "attempts": None,
            "unique_questions": None,
        }
        with tempfile.TemporaryDirectory() as tmp:
            metadata_path = Path(tmp) / "question_counts_metadata.json"
            metadata_path.write_text(json.dumps({
                "providers": {
                    "amboss": {
                        "banks": {
                            "Cardiology": {"count_metric": "answer_attempts"}
                        }
                    }
                }
            }))
            error = amboss_metric_change(activity, metadata_path)
        self.assertIn("retaining the previous cumulative series", error)

    def test_partial_provider_failure_preserves_success_and_stale_provider_timestamp(self) -> None:
        async def run_test() -> None:
            failures = {}

            async def successful_mksap():
                return 112

            async def failed_amboss():
                raise RuntimeError("analysis page unavailable")

            mksap = await fetch_provider("MKSAP", successful_mksap, failures)
            amboss = await fetch_provider("AMBOSS", failed_amboss, failures)
            self.assertEqual(mksap, 112)
            self.assertIsNone(amboss)
            self.assertEqual(failures, {"AMBOSS": "analysis page unavailable"})

            with tempfile.TemporaryDirectory() as tmp:
                counts_path = Path(tmp) / "question_counts.json"
                metadata_path = Path(tmp) / "question_counts_metadata.json"
                counts_path.write_text(json.dumps({
                    "mksap": {"2026-12-07": 111},
                    "amboss": {"Cardiology": {"2026-12-07": 216}},
                }))
                metadata_path.write_text(json.dumps({
                    "version": 1,
                    "timezone": "UTC",
                    "snapshot_date_semantics": "fetch date",
                    "providers": {
                        "mksap": {},
                        "amboss": {
                            "banks": {
                                "Cardiology": {"last_fetched_at": "2026-12-07T20:00:00+00:00"}
                            }
                        },
                    },
                }))
                record_counts(
                    mksap,
                    amboss,
                    datetime(2026, 12, 8, 16, tzinfo=timezone.utc),
                    counts_path,
                    metadata_path,
                )
                counts = json.loads(counts_path.read_text())
                metadata = json.loads(metadata_path.read_text())
                self.assertEqual(counts["mksap"]["2026-12-08"], 112)
                self.assertEqual(counts["amboss"]["Cardiology"]["2026-12-07"], 216)
                self.assertEqual(
                    metadata["providers"]["amboss"]["banks"]["Cardiology"]["last_fetched_at"],
                    "2026-12-07T20:00:00+00:00",
                )
                self.assertEqual(
                    metadata["providers"]["mksap"]["historical_metric_continuity"],
                    "unverified_before_first_metadata_snapshot",
                )

        asyncio.run(run_test())


if __name__ == "__main__":
    unittest.main()

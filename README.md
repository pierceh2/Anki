# Anki

## Question bank counts

The `Update question bank counts` GitHub Actions workflow records MKSAP's
displayed completed-question count and AMBOSS's current analysis count. It
runs approximately at 9am, noon, 6pm, and 11pm America/New_York. GitHub Actions
cron uses UTC, so the workflow schedules midpoint UTC times within 30 minutes
of each target in both standard and daylight time. Runs are not discarded or
delayed based on their actual start time; `workflow_dispatch` runs immediately.
Each provider is fetched independently. On a partial failure, successful
provider data is saved, the failed provider's old values and fetch timestamp
remain unchanged, and the workflow reports failure. The commit step still
publishes successful provider updates.

The existing `question_counts.json` format and cumulative metrics are retained:

```json
{
  "mksap": {
    "YYYY-MM-DD": 111
  },
  "amboss": {
    "Cardiology": {
      "YYYY-MM-DD": 228
    }
  }
}
```

The date keys are America/New_York **fetch dates**, not study dates. Values are
cumulative snapshots; an unchanged run on the same date overwrites the same
date key rather than appending another record. MKSAP's page exposes its
displayed completed-question total, but does not distinguish attempts from
unique questions. AMBOSS explicitly reports both attempts and unique questions
when its analysis text says “attempts across ... unique questions”; the legacy
count remains the attempts value. When AMBOSS only says “questions answered
out of”, the exporter preserves that displayed count and marks attempts versus
unique questions as unspecified.

`question_counts_metadata.json` is a separate, versioned freshness/metric
sidecar. It does not replace or reset the cumulative JSON:

```json
{
  "version": 1,
  "timezone": "UTC",
  "snapshot_date_semantics": "Date keys in question_counts.json are fetch dates for cumulative snapshots, not dates of study.",
  "providers": {
    "mksap": {
      "last_fetched_at": "2026-12-09T15:00:00+00:00",
      "count_metric": "displayed_completed_questions",
      "attempts_vs_unique": "not exposed by the page counter"
    },
    "amboss": {
      "banks": {
        "Cardiology": {
          "last_fetched_at": "2026-12-09T15:00:00+00:00",
          "count_metric": "answer_attempts",
          "attempts": 228,
          "unique_questions": 216
        }
      }
    }
  }
}
```

The exporter currently reads only cumulative counters from the authenticated
MKSAP question-bank page and AMBOSS performance-analysis page. It does not
extract dates or per-day session records from either page. Therefore no
versioned daily-activity history is emitted: cumulative increases cannot be
assigned to individual study dates, and the fetch timestamps in the sidecar
must not be treated as study timestamps. The exact availability of other
historical activity views has not been live-verified in this environment.

Add these repository Actions secrets before enabling the workflow:

- `MKSAP_USERNAME`
- `MKSAP_PASSWORD`
- `AMBOSS_EMAIL`
- `AMBOSS_PASSWORD`

## Anki due counts and study history

The `Update Anki counts` workflow downloads a temporary, read-only copy of the
collection from AnkiWeb. It refuses a server request to upload. It publishes
aggregate counts only; credentials, card content, and individual review records
are not written to the repository.

`counts.json` retains its existing `new`, `learn`, `review`, `total_due`,
`decks`, and `updated` fields. The versioned `study_history` object adds:

- `version`: schema version (`1`).
- `timezone`: `America/New_York`.
- `rollover_hour`: the collection's configured rollover hour, in local time.
- `retention_days`: `90`; `oldest_day` and `through_day` delimit the retained
  90 Anki study dates, inclusive.
- `days`: one row per retained study date. Each row has `date` and `decks`;
  each deck has stable top-level `deck_id`, current top-level `name`,
  `cards_studied`, and `answers`. All current top-level decks appear on every
  date; absent activity is represented by zero.

An answer is a revlog entry whose type is learning (0), review (1), relearning
(2), or cram/filtered-deck (3). The credit count is distinct cards per study
date and top-level deck; `answers` counts those entries separately. Repeated
answers to one card in a day therefore yield one card credit and multiple
answers. Manual reschedule entries (type 4) and other non-study types are
excluded. Study dates use Anki's rollover hour in Eastern time, including
daylight-saving transitions.

`study_reconciliation.json` is a separate aggregate snapshot of the latest 14
Anki study dates, including the current study date. Each date includes its
Eastern `starts_at` and `ends_at` boundary and every top-level deck with
`cards_studied` and `answers`. Its `uncertainty` field describes attribution
and correction limitations. Its exact top-level fields are `version`,
`timezone`, `rollover_hour`, `window_study_days`, `latest_study_day`,
`generated_at`, `uncertainty`, and `days`. A day has `date`, `starts_at`,
`ends_at`, and `decks`, using the same deck count fields as `study_history`.
This is historical evidence for comparison with the app's retained records,
not an award instruction.

### iOS integration handoff

Treat `(study_history.version, date, deck_id)` as a dated aggregate counter.
On the first successful import, persist a baseline of the current
`cards_studied` values and do not reward the historical totals. On later syncs,
compare each key against a persisted high-water mark and grant only a positive
increase; persist the maximum observed value so retries cannot duplicate a
credit. Do not treat missing rows, a shorter history, or a changed deck name as
new activity. Use `deck_id` for identity and `name` for display.

The exporter retains 90 study dates; activity older than `oldest_day` is no
longer available for normal syncing. Keep app-side deduplication records long
enough to cover sync gaps, and do not award an expired history window when it
first becomes visible. A lowered count is a possible history correction: do
not revoke past rewards or lower a high-water mark in a way that permits
re-awarding. A later increase in an already-observed aggregate cannot be
distinguished from a retroactive correction using aggregates alone.

The separate 14-day reconciliation report must be compared once with the app's
retained study/reward records before any one-time adjustment. Do not use it as
part of routine syncing or reward all of its totals. Revlog entries do not
contain historical deck IDs, so exports group them by the card's current deck
(or its original deck while in a filtered deck); moved cards can shift
historical attribution. Renamed decks keep their IDs but display their current
names. Deleted cards/history and edited review records may be absent or may
change prior totals. Aggregate data cannot identify which individual cards the
app previously credited.

Example (abridged):

```json
{
  "new": 105,
  "learn": 34,
  "review": 949,
  "total_due": 1088,
  "decks": [{"name": "Mandarin", "new": 10, "learn": 2, "review": 4}],
  "updated": "2026-12-09T01:00:00+00:00",
  "study_history": {
    "version": 1,
    "timezone": "America/New_York",
    "rollover_hour": 4,
    "retention_days": 90,
    "oldest_day": "2026-09-11",
    "through_day": "2026-12-09",
    "days": [{
      "date": "2026-12-09",
      "decks": [{
        "deck_id": 10,
        "name": "Mandarin",
        "cards_studied": 3,
        "answers": 7
      }]
    }]
  }
}
```

The reconciliation report has the same `decks` count shape under each day,
plus explicit `starts_at`/`ends_at` boundaries, report-window metadata, and
uncertainty notes.

```json
{
  "version": 1,
  "timezone": "America/New_York",
  "rollover_hour": 4,
  "window_study_days": 14,
  "latest_study_day": "2026-12-09",
  "generated_at": "2026-12-09T14:00:00+00:00",
  "uncertainty": ["Historical deck attribution uses each card's current deck."],
  "days": [{
    "date": "2026-12-09",
    "starts_at": "2026-12-09T04:00:00-05:00",
    "ends_at": "2026-12-10T04:00:00-05:00",
    "decks": [{
      "deck_id": 10,
      "name": "Mandarin",
      "cards_studied": 3,
      "answers": 7
    }]
  }]
}
```
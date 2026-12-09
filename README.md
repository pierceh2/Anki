# Anki

## Question bank counts

The `Update question bank counts` GitHub Actions workflow records MKSAP's
completed-question count and AMBOSS's answered-question count by date. AMBOSS
history is separated by the bank name shown on its performance analysis page.
The scheduled run targets 8:45pm Eastern and adds a random delay of up to
30 minutes. Use `workflow_dispatch` to run it immediately.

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
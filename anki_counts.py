"""Download a read-only copy of your collection from AnkiWeb and export counts.

Never uploads: the local collection is a throwaway copy, and the only sync
action ever taken is a full DOWNLOAD, so your real collection can't be touched.

Env vars: ANKIWEB_USER, ANKIWEB_PASS
"""
import json
import os
import sys
import tempfile
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

OUT = Path("counts.json")
REPORT_OUT = Path("study_reconciliation.json")
STUDY_TIMEZONE = "America/New_York"
HISTORY_DAYS = 90
REPORT_DAYS = 14
STUDY_REVLOG_TYPES = frozenset((0, 1, 2, 3))  # learning, review, relearning, cram


def build_counts(col):
    tree = col.sched.deck_due_tree()
    decks = []
    for node in tree.children:  # top-level decks; counts include subdecks
        decks.append(
            {
                "name": node.name,
                "new": node.new_count,
                "learn": node.learn_count,
                "review": node.review_count,
            }
        )
    return {
        "new": sum(d["new"] for d in decks),
        "learn": sum(d["learn"] for d in decks),
        "review": sum(d["review"] for d in decks),
        "total_due": sum(d["new"] + d["learn"] + d["review"] for d in decks),
        "decks": decks,
    }


def study_day_for_timestamp(timestamp_ms, zone, rollover_hour):
    local = datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).astimezone(zone)
    study_day = local.date()
    if local.hour < rollover_hour:
        study_day -= timedelta(days=1)
    return study_day


def study_day_start(day, zone, rollover_hour):
    boundary = datetime.combine(day, time(hour=rollover_hour), tzinfo=zone)
    normalized = boundary.astimezone(timezone.utc).astimezone(zone)
    if normalized.date() != day or normalized.hour != rollover_hour:
        return normalized
    return boundary


def deck_groups(deck_rows):
    """Map each extant deck ID to its top-level deck ID and name."""
    names_by_id = {
        int(deck_id): name.replace("\x1f", "::")
        for deck_id, name in deck_rows
    }
    ids_by_name = {name: deck_id for deck_id, name in names_by_id.items()}
    groups = {}
    for deck_id, name in names_by_id.items():
        top_name = name.split("::", 1)[0]
        top_id = ids_by_name.get(top_name)
        if top_id is None:
            raise ValueError(f"Top-level deck missing for Anki deck ID {deck_id}")
        groups[deck_id] = (top_id, top_name)
    return names_by_id, groups


def aggregate_reviews(reviews, deck_rows, zone, rollover_hour, first_day, last_day):
    """Aggregate revlog rows as dated per-top-level-deck activity counts."""
    _, groups = deck_groups(deck_rows)
    top_decks = {
        group_id: group_name
        for group_id, group_name in groups.values()
    }
    answers = defaultdict(int)
    studied_cards = defaultdict(set)

    for review_id, card_id, review_type, deck_id, original_deck_id in reviews:
        if review_type not in STUDY_REVLOG_TYPES:
            continue
        study_day = study_day_for_timestamp(review_id, zone, rollover_hour)
        if study_day < first_day or study_day > last_day:
            continue

        # Anki stores the original deck on cards studied from a filtered deck.
        source_deck_id = int(original_deck_id or deck_id)
        group = groups.get(source_deck_id)
        if group is None:
            raise ValueError(
                f"Review references unknown Anki deck ID {source_deck_id}"
            )
        top_id, _ = group
        key = (study_day, top_id)
        answers[key] += 1
        studied_cards[key].add(int(card_id))

    daily = {}
    day = first_day
    while day <= last_day:
        daily[day.isoformat()] = [
            {
                "deck_id": deck_id,
                "name": name,
                "cards_studied": len(studied_cards[(day, deck_id)]),
                "answers": answers[(day, deck_id)],
            }
            for deck_id, name in sorted(top_decks.items())
        ]
        day += timedelta(days=1)
    return daily


def build_study_exports(col, now=None):
    now = now or datetime.now(timezone.utc)
    zone = ZoneInfo(STUDY_TIMEZONE)
    rollover_hour = col.get_config("rollover", 4)
    if not isinstance(rollover_hour, int) or not 0 <= rollover_hour <= 23:
        raise ValueError(f"Invalid Anki study-day rollover hour: {rollover_hour!r}")

    today = study_day_for_timestamp(
        int(now.timestamp() * 1000), zone, rollover_hour
    )
    history_start = today - timedelta(days=HISTORY_DAYS - 1)
    report_start = today - timedelta(days=REPORT_DAYS - 1)
    query_start = study_day_start(history_start, zone, rollover_hour)
    query_end = study_day_start(today + timedelta(days=1), zone, rollover_hour)

    deck_rows = col.db.all("select id, name from decks")
    reviews = col.db.all(
        "select r.id, r.cid, r.type, c.did, c.odid "
        "from revlog r join cards c on c.id = r.cid "
        "where r.type in (0, 1, 2, 3) and r.id >= ? and r.id < ?",
        int(query_start.timestamp() * 1000),
        int(query_end.timestamp() * 1000),
    )
    daily = aggregate_reviews(
        reviews, deck_rows, zone, rollover_hour, history_start, today
    )

    history = {
        "version": 1,
        "timezone": STUDY_TIMEZONE,
        "rollover_hour": rollover_hour,
        "retention_days": HISTORY_DAYS,
        "oldest_day": history_start.isoformat(),
        "through_day": today.isoformat(),
        "days": [
            {"date": day, "decks": decks}
            for day, decks in daily.items()
        ],
    }

    report_days = []
    for offset in range(REPORT_DAYS):
        study_date = report_start + timedelta(days=offset)
        next_date = study_date + timedelta(days=1)
        report_days.append(
            {
                "date": study_date.isoformat(),
                "starts_at": study_day_start(
                    study_date, zone, rollover_hour
                ).isoformat(),
                "ends_at": study_day_start(
                    next_date, zone, rollover_hour
                ).isoformat(),
                "decks": daily[study_date.isoformat()],
            }
        )
    report = {
        "version": 1,
        "timezone": STUDY_TIMEZONE,
        "rollover_hour": rollover_hour,
        "window_study_days": REPORT_DAYS,
        "latest_study_day": today.isoformat(),
        "uncertainty": [
            "Revlog entries do not record historical deck IDs; activity is grouped "
            "using each card's current deck (or original deck when in a filtered deck).",
            "Moving a card can therefore change historical deck attribution; deleted "
            "cards or removed review history cannot be reconstructed.",
            "Anki review-history edits or sync corrections can change aggregate counts.",
        ],
        "days": report_days,
    }
    return history, report


def write_json_if_changed(path, payload, timestamp_field):
    if path.exists():
        old = json.loads(path.read_text())
        old.pop(timestamp_field, None)
        if old == payload:
            return False

    output = dict(payload)
    output[timestamp_field] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    path.write_text(json.dumps(output, indent=2) + "\n")
    return True


def main():
    user = os.environ["ANKIWEB_USER"]
    password = os.environ["ANKIWEB_PASS"]

    from anki.collection import Collection

    with tempfile.TemporaryDirectory() as tmp:
        col = Collection(os.path.join(tmp, "collection.anki2"))
        try:
            auth = col.sync_login(username=user, password=password, endpoint=None)
            out = col.sync_collection(auth, sync_media=False)
            if out.new_endpoint:
                auth.endpoint = out.new_endpoint

            # Fresh empty collection -> server asks for a full download.
            if out.required in (out.FULL_DOWNLOAD, out.FULL_SYNC):
                col.close_for_full_sync()
                col.full_upload_or_download(auth=auth, server_usn=None, upload=False)
                col.reopen(after_full_sync=True)
            elif out.required == out.FULL_UPLOAD:
                sys.exit("Server wanted an upload; refusing (read-only script).")

            counts = build_counts(col)
            history, report = build_study_exports(col)
        finally:
            col.close()

    counts["study_history"] = history
    counts_changed = write_json_if_changed(OUT, counts, "updated")
    report_changed = write_json_if_changed(REPORT_OUT, report, "generated_at")
    if not counts_changed and not report_changed:
        print("No change.")
    else:
        print(
            f"Updated study aggregates: {counts['total_due']} due; "
            f"latest study day {history['through_day']}"
        )


if __name__ == "__main__":
    main()
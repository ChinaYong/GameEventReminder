"""Reminder node calculation and idempotent rebuild engine."""

from __future__ import annotations

import json
import sqlite3
import unicodedata
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import datetime, timedelta

from ger.config import AppConfig, MonitoringSettings
from ger.db import Database
from ger.models import EventRecord, EventStatus, ReminderStatus
from ger.time_utils import format_utc_iso, parse_iso_datetime, parse_offset, utc_now


_TITLE_TRANSLATION = str.maketrans(
    "•・‧∙:-—–",
    "········",
    "\"'“”‘’「」『』【】[]《》",
)
_SUPPRESSED_TRIGGER = "Reminder became due before monitoring resumed"
_SUPPRESSED_REASONS = {_SUPPRESSED_TRIGGER, "Reminder became due while the event was blacklisted"}


def _normalize_title(title: str) -> str:
    normalized = unicodedata.normalize("NFKC", title).translate(_TITLE_TRANSLATION).casefold()
    return "".join(normalized.split())


def _matches_end_only_title(title: str, names: Sequence[str]) -> bool:
    if not names:
        return False
    normalized = _normalize_title(title)
    for name in names:
        prefix = _normalize_title(name)
        if prefix and (normalized == prefix or normalized.startswith(f"{prefix}·")):
            return True
    return False


def compute_desired_reminders(
    event: EventRecord,
    config: AppConfig,
) -> dict[str, tuple[str, str, datetime]]:
    """Build {rule_key: (anchor, offset_label, trigger_at_utc)} for an event."""
    rule = config.get_reminder_rule(event.game, event.event_type)
    desired: dict[str, tuple[str, str, datetime]] = {}

    if event.start_time is not None and not _matches_end_only_title(
        event.title, config.end_only_events.get(event.game, ())
    ):
        for offset_str in rule.start_offsets:
            delta = parse_offset(offset_str)
            trigger_at = event.start_time + delta
            desired[f"start:{offset_str}"] = ("start", offset_str, trigger_at)

    if event.end_time is not None:
        for offset_str in rule.end_offsets:
            delta = parse_offset(offset_str)
            trigger_at = event.end_time + delta
            desired[f"end:{offset_str}"] = ("end", offset_str, trigger_at)

    return desired


def _applied_end_only_events(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT end_only_events FROM reminder_settings WHERE id = 1").fetchone()
    return row["end_only_events"] if row else "{}"


def reconcile_end_only_reminders(
    db: Database,
    config: AppConfig,
    *,
    now: datetime | None = None,
    connection: sqlite3.Connection | None = None,
) -> None:
    """Apply a changed end-only list to already-persisted start reminders."""
    configured = json.dumps(config.end_only_events, ensure_ascii=False, sort_keys=True)
    with db.connect() if connection is None else nullcontext(connection) as conn:
        if connection is None:
            conn.execute("BEGIN IMMEDIATE")
        applied = _applied_end_only_events(conn)
        if applied == configured:
            return
        previous: dict[str, list[str]] = json.loads(applied)
        current = now or utc_now()
        for game in previous.keys() | config.end_only_events.keys():
            old_names = previous.get(game, ())
            new_names = config.end_only_events.get(game, ())
            if old_names == new_names:
                continue
            for event in db.list_events(
                game=game,
                status=EventStatus.ACTIVE,
                include_past=True,
                limit=-1,
                connection=conn,
            ):
                if _matches_end_only_title(event.title, old_names) != _matches_end_only_title(
                    event.title, new_names
                ):
                    _rebuild_reminders(conn, config, event, current=current, start_only=True)

        conn.execute(
            """
            INSERT INTO reminder_settings (id, end_only_events) VALUES (1, ?)
            ON CONFLICT (id) DO UPDATE SET end_only_events = excluded.end_only_events
            """,
            (configured,),
        )


def _is_blacklisted(config: AppConfig, event: EventRecord) -> bool:
    return event.source_id != "manual" and config.is_title_blacklisted(event.game, event.title)


def reconcile_reminder_policies(
    db: Database,
    config: AppConfig,
    *,
    now: datetime | None = None,
    connection: sqlite3.Connection | None = None,
) -> None:
    """Apply title rules to persisted reminders before scheduling or dispatching."""
    current = now or utc_now()
    with db.connect() if connection is None else nullcontext(connection) as conn:
        if connection is None:
            conn.execute("BEGIN IMMEDIATE")
        for event in db.list_blacklist_candidates(list(config.event_blacklist), connection=conn):
            if event.blacklisted != _is_blacklisted(config, event):
                _rebuild_reminders(conn, config, event, current=current)
        reconcile_end_only_reminders(db, config, now=current, connection=conn)


def reconcile_monitoring(
    db: Database,
    config: AppConfig,
    *,
    settings: MonitoringSettings | None = None,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Load or save monitoring settings and apply them to events and reminders atomically."""
    current = now or utc_now()
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        effective_settings = settings if settings is not None else db.get_monitoring_settings(connection=conn)
        effective_config = config.model_copy()
        effective_config.apply_monitoring_settings(effective_settings)
        if settings is not None:
            db.save_monitoring_settings(settings, connection=conn)

        muted, restored = db.reconcile_watched_games(effective_config.watched_games, connection=conn)
        for event in restored:
            _rebuild_reminders(conn, effective_config, event, current=current, future_only=True)
        reconcile_reminder_policies(db, effective_config, now=current, connection=conn)

    config.apply_monitoring_settings(effective_settings)
    return muted, len(restored)


def rebuild_reminders_for_event(
    db: Database,
    config: AppConfig,
    event: EventRecord,
    *,
    now: datetime | None = None,
    connection: sqlite3.Connection | None = None,
) -> None:
    """Idempotently synchronize reminder rows for a single event.

    - Muted/done events have all pending reminders moved to 'muted'.
    - Active events compute desired reminder nodes.
    - Nodes that are already past `now - grace_period` are marked 'skipped' to avoid
      flooding notifications for historical events on first import.
    - Already-sent nodes stay 'sent' unless the event's schedule shifted to a new future time.
    """
    with db.connect() if connection is None else nullcontext(connection) as conn:
        if connection is None:
            conn.execute("BEGIN IMMEDIATE")
            config.apply_monitoring_settings(db.get_monitoring_settings(connection=conn))
        persisted = db.get_event(event.id, connection=conn)
        if persisted is not None:
            _rebuild_reminders(conn, config, persisted, current=now or utc_now())
            event.blacklisted = persisted.blacklisted


def _rebuild_reminders(
    conn: sqlite3.Connection,
    config: AppConfig,
    event: EventRecord,
    *,
    current: datetime,
    start_only: bool = False,
    future_only: bool = False,
) -> None:
    now_iso = format_utc_iso(current)
    blacklisted = _is_blacklisted(config, event)
    unblocked = event.blacklisted and not blacklisted
    if event.blacklisted != blacklisted:
        conn.execute("UPDATE events SET blacklisted = ? WHERE id = ?", (blacklisted, event.id))
        event.blacklisted = blacklisted

    if blacklisted or event.status != EventStatus.ACTIVE:
        conn.execute(
            """
            UPDATE reminders
            SET status = ?, updated_at = ?
            WHERE event_id = ? AND status IN (?, ?)
            """,
            (
                ReminderStatus.MUTED.value,
                now_iso,
                event.id,
                ReminderStatus.PENDING.value,
                ReminderStatus.QUEUED.value,
            ),
        )
        return

    rule = config.get_reminder_rule(event.game, event.event_type)
    lookback_minutes = rule.grace_period_minutes
    if config.notifications.mode == "digest":
        lookback_minutes = max(lookback_minutes, config.notifications.digest_lookback_hours * 60)
    grace_cutoff = current - timedelta(minutes=lookback_minutes)
    event_already_ended = event.end_time is not None and event.end_time <= current

    start_only = start_only and not unblocked
    desired = compute_desired_reminders(event, config)
    if start_only:
        desired = {key: node for key, node in desired.items() if node[0] == "start"}
    existing_rows = conn.execute(
        "SELECT * FROM reminders WHERE event_id = ? AND (NOT ? OR anchor = 'start')",
        (event.id, start_only),
    ).fetchall()
    existing_by_key = {row["rule_key"]: row for row in existing_rows}

    # Remove obsolete non-sent reminders whose rule no longer applies
    for rule_key, row in existing_by_key.items():
        if rule_key not in desired and row["status"] != ReminderStatus.SENT.value:
            conn.execute("DELETE FROM reminders WHERE id = ?", (row["id"],))

    for rule_key, (anchor, offset_label, trigger_at) in desired.items():
        trigger_iso = format_utc_iso(trigger_at)
        existing = existing_by_key.get(rule_key)
        missed_while_muted = ((future_only or unblocked) and trigger_at <= current) or (
            existing is not None
            and existing["last_error"] in _SUPPRESSED_REASONS
            and existing["trigger_at"] == trigger_iso
        )
        # For start reminders on already-started events, skip if the start time itself has passed
        # beyond grace_period_minutes (so ongoing events imported mid-way only trigger end reminders).
        start_already_past = (
            anchor == "start"
            and event.start_time is not None
            and event.start_time < current - timedelta(minutes=rule.grace_period_minutes)
        )
        is_stale = (
            event_already_ended or start_already_past or trigger_at < grace_cutoff
            or missed_while_muted
        )
        initial_status = (
            ReminderStatus.SKIPPED.value if is_stale else ReminderStatus.PENDING.value
        )
        last_error = _SUPPRESSED_TRIGGER if missed_while_muted else None

        if existing is None:
            conn.execute(
                """
                INSERT INTO reminders (
                    event_id, rule_key, anchor, offset_label, trigger_at,
                    status, retry_count, last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    event.id,
                    rule_key,
                    anchor,
                    offset_label,
                    trigger_iso,
                    initial_status,
                    last_error,
                    now_iso,
                    now_iso,
                ),
            )
            continue

        if existing["status"] == ReminderStatus.SENT.value:
            old_trigger = parse_iso_datetime(existing["trigger_at"])
            if abs((trigger_at - old_trigger).total_seconds()) >= 60 and trigger_at > current:
                conn.execute(
                    """
                    UPDATE reminders
                    SET trigger_at = ?, status = ?, retry_count = 0,
                        last_error = NULL, sent_at = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (trigger_iso, ReminderStatus.PENDING.value, now_iso, existing["id"]),
                )
            continue

        # Preserve queued status if trigger_at did not move into the future
        new_status = initial_status
        if existing["status"] == ReminderStatus.QUEUED.value and not is_stale and trigger_at <= current:
            new_status = ReminderStatus.QUEUED.value
        elif (
            existing["status"] == ReminderStatus.FAILED.value
            and existing["trigger_at"] == trigger_iso
            and not missed_while_muted
        ):
            new_status = ReminderStatus.FAILED.value
        if not missed_while_muted and existing["last_error"] not in _SUPPRESSED_REASONS:
            last_error = existing["last_error"]

        conn.execute(
            """
            UPDATE reminders
            SET anchor = ?, offset_label = ?, trigger_at = ?,
                status = ?, last_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (anchor, offset_label, trigger_iso, new_status, last_error, now_iso, existing["id"]),
        )

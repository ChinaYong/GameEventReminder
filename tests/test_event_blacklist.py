"""Integration tests for title exclusions and reminders on persisted events."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest

from ger.api import create_app
from ger.config import AppConfig, NotificationConfig, NotifierConfig, ReminderRuleConfig, SourceConfig
from ger.db import Database
from ger.dispatcher import dispatch_due_reminders
from ger.models import EventStatus, RawEvent, ReminderStatus
from ger.reminders import rebuild_reminders_for_event
from ger.sync import run_sync
from ger.time_utils import parse_iso_datetime, utc_now

GAME = "崩坏：星穹铁道"
KEYWORDS = ["重返群星之旅", "货币战争", "无名勋礼"]


@pytest.mark.asyncio
async def test_title_blacklist_filters_structured_sources(tmp_path) -> None:
    config = AppConfig(
        event_blacklist={GAME: [*KEYWORDS, "  "]},
        sources=[SourceConfig(id="gameg", type="gameg_site", options={"games": ["honkai-star-rail"]})],
    )
    titles = ["重返群星之旅", "货币战争•入画奇航", "新版无名勋礼", "限时试炼"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(200, json={"tree": [
                {"type": "blob", "path": "data/honkai-star-rail/cn-2099.yaml"},
            ]})
        activities = "\n".join(
            f"  - id: e-{index}\n    name: '{title}'\n    end: '2099-05-05T04:00:00+08:00'"
            for index, title in enumerate(titles)
        )
        return httpx.Response(200, text=f"game: honkai-star-rail\nregion: cn\nevents:\n{activities}\n")

    db = Database(tmp_path / "ingestion.db")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await run_sync(db, config, client=client)
    assert report.sources[0].ok and report.sources[0].skipped_filtered == 3
    assert [event.title for event in db.list_events()] == ["限时试炼"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["digest", "realtime"])
async def test_blacklisted_events_stay_visible_but_do_not_dispatch(tmp_path, mode) -> None:
    now = parse_iso_datetime("2099-05-01T12:00:00+08:00")
    start = now - timedelta(minutes=5)
    end = now + timedelta(days=3)
    base = AppConfig(
        reminders=ReminderRuleConfig(start_offsets=["0m", "-5m"], end_offsets=["0m"]),
        notifications=NotificationConfig(mode=mode),
        notifiers=[NotifierConfig(id="ntfy", type="ntfy", server="https://ntfy.example", topic="test")],
    )
    config = base.model_copy(update={"event_blacklist": {GAME: KEYWORDS}})
    db = Database(tmp_path / "dispatch.db")
    blocked, _ = db.upsert_from_source(RawEvent(
        source_id="auto", external_key="blocked", game=GAME, title="货币战争•入画奇航",
        start_time=start, end_time=end, needs_review=True,
    ))
    muted, _ = db.upsert_from_source(RawEvent(
        source_id="auto", external_key="muted", game=GAME, title="新版无名勋礼",
        start_time=start, end_time=end,
    ))
    db.update_event(muted.id, fields={"status": EventStatus.MUTED})
    other_game, _ = db.upsert_from_source(RawEvent(
        source_id="auto", external_key="other-game", game="其他游戏", title="其他游戏货币战争",
        start_time=start, end_time=end,
    ))
    manual = db.create_manual_event(
        game=GAME, title="手动重返群星之旅", start_time=start, end_time=end
    )
    for event in (blocked, other_game, manual):
        rebuild_reminders_for_event(db, base, event, now=now)
    first_start = db.list_reminders_for_event(blocked.id)[0]
    db.mark_reminder_status(first_start.id, ReminderStatus.QUEUED)

    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["message"])
        return httpx.Response(200, json={"id": "sent"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await dispatch_due_reminders(db, config, now=now, client=client)
        message = "\n".join(sent)
        assert blocked.title not in message
        assert manual.title in message and other_game.title in message

        event = db.get_event(blocked.id)
        assert event.blacklisted and event.status == EventStatus.ACTIVE
        assert event.needs_review
        assert {node.status for node in db.list_reminders_for_event(blocked.id)} == {ReminderStatus.MUTED}
        assert all(item.id != blocked.id for _, item in db.list_queued_reminders())

        await dispatch_due_reminders(db, base, now=now, client=client)
        restored = db.get_event(blocked.id)
        assert not restored.blacklisted and restored.status == EventStatus.ACTIVE
        assert db.get_event(muted.id).status == EventStatus.MUTED
        rebuild_reminders_for_event(db, base, restored, now=now)
        statuses = {node.anchor: node.status for node in db.list_reminders_for_event(blocked.id)}
        assert statuses == {"start": ReminderStatus.SKIPPED, "end": ReminderStatus.PENDING}


@pytest.mark.asyncio
async def test_api_blacklist_migrates_old_database_and_updates_on_rename(tmp_path) -> None:
    config = AppConfig(event_blacklist={GAME: KEYWORDS})
    db_path = tmp_path / "api.db"
    db = Database(db_path)
    event, _ = db.upsert_from_source(RawEvent(
        source_id="auto", external_key="1", game=GAME, title="重返群星之旅",
        start_time=utc_now() + timedelta(days=3), needs_review=True,
    ))
    with db.connect() as connection:
        connection.execute("ALTER TABLE events DROP COLUMN blacklisted")
    db = Database(db_path)
    app = create_app(config, db=db, enable_scheduler=False)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/events", params={"needs_review": True})
        [activity] = response.json()
        assert activity["id"] == event.id and activity["blacklisted"] is True
        assert (await client.get("/queue")).json()["count"] == 0
        assert "已停发提醒" in (await client.get("/")).text
        response = await client.patch(f"/events/{event.id}", json={"title": "有名的活动"})
        assert response.json()["event"]["blacklisted"] is False
        assert response.json()["reminders"][0]["status"] == "pending"

"""Web monitoring settings, persistence, and immediate reminder reconciliation."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest

from ger.api import create_app
from ger.cli import _load
from ger.config import ApiConfig, AppConfig, ReminderRuleConfig, SourceConfig, load_config
from ger.db import Database
from ger.models import EventStatus, RawEvent, ReminderStatus
from ger.reminders import rebuild_reminders_for_event
from ger.sync import run_sync
from ger.time_utils import utc_now

SETTINGS_URL = "/settings/monitoring"
STAR_RAIL = "崩坏：星穹铁道"
GENSHIN = "原神"


@pytest.mark.asyncio
async def test_monitoring_settings_apply_on_save_and_persist(tmp_path) -> None:
    config_path = tmp_path / "config.yaml"
    yaml_text = (
        f"db_path: {tmp_path / 'settings.db'}\n"
        f"watched_games: ['{STAR_RAIL}', '{GENSHIN}']\n"
        "api:\n  auth_token: test-token\n"
        "reminders:\n  start_offsets: ['0m']\n  end_offsets: ['0m']\n"
    )
    config_path.write_text(yaml_text, encoding="utf-8")
    config = load_config(config_path)
    db = Database(config.db_path)
    now = utc_now()
    start, end = now - timedelta(minutes=1), now + timedelta(days=2)

    def automatic_event(game: str, title: str):
        event, _ = db.upsert_from_source(RawEvent(
            source_id="test-source", external_key=title, game=game,
            title=title, start_time=start, end_time=end,
        ))
        rebuild_reminders_for_event(db, config, event, now=now)
        return event

    blacklisted = automatic_event(STAR_RAIL, "货币战争•入画奇航")
    unwatched = automatic_event(GENSHIN, "限时活动甲")
    manually_muted = automatic_event(GENSHIN, "独立玩法乙")
    db.update_event(manually_muted.id, fields={"status": EventStatus.MUTED})
    rebuild_reminders_for_event(db, config, db.get_event(manually_muted.id), now=now)
    manual = db.create_manual_event(game=STAR_RAIL, title="手动货币战争", start_time=start, end_time=end)
    rebuild_reminders_for_event(db, config, manual, now=now)

    app = create_app(config, db=db, enable_scheduler=False)
    headers = {"Authorization": "Bearer test-token"}
    wanted = {"watched_games": [STAR_RAIL], "event_blacklist": {STAR_RAIL: ["货币战争"]}}
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert (await client.get(SETTINGS_URL)).status_code == 401
        assert (await client.put(SETTINGS_URL, json=wanted)).status_code == 401
        assert (await client.get(SETTINGS_URL, headers=headers)).json() == {
            "watched_games": [STAR_RAIL, GENSHIN], "event_blacklist": {},
        }
        assert (await client.put(SETTINGS_URL, headers=headers, json={
            **wanted, "api": {"auth_token": "unapproved-change"},
        })).status_code == 422
        assert (await client.put(SETTINGS_URL, headers=headers, json={"watched_games": []})).status_code == 422
        assert db.get_monitoring_settings() is None

        before = await client.get("/queue", headers=headers)
        assert {row["event_id"] for row in before.json()["items"]} == {blacklisted.id, unwatched.id, manual.id}

        saved = await client.put(SETTINGS_URL, headers=headers, json={
            "watched_games": [f" {STAR_RAIL} ", STAR_RAIL, ""],
            "event_blacklist": {f" {STAR_RAIL} ": [" 货币战争 ", "货币战争", ""]},
        })
        assert saved.status_code == 200 and saved.json() == wanted
        assert config.watched_games == [STAR_RAIL]
        assert db.get_event(blacklisted.id).blacklisted
        assert db.get_event(unwatched.id).status == EventStatus.MUTED
        for event in (blacklisted, unwatched):
            assert {node.status for node in db.list_reminders_for_event(event.id)} == {ReminderStatus.MUTED}
        after = await client.get("/queue", headers=headers)
        assert {row["event_id"] for row in after.json()["items"]} == {manual.id}
        assert "保存并生效" in (await client.get("/")).text

    assert config_path.read_text(encoding="utf-8") == yaml_text
    cli_config, _ = _load(str(config_path))
    assert cli_config.watched_games == wanted["watched_games"]
    assert cli_config.event_blacklist == wanted["event_blacklist"]

    restarted_config = load_config(config_path)
    app = create_app(restarted_config, enable_scheduler=False)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers=headers
    ) as client:
        assert (await client.get(SETTINGS_URL)).json() == wanted
        cleared = {"watched_games": [], "event_blacklist": {}}
        assert (await client.put(SETTINGS_URL, json=cleared)).json() == cleared
        assert restarted_config.watched_games == []
        assert db.get_event(unwatched.id).status == EventStatus.ACTIVE
        assert db.get_event(manually_muted.id).status == EventStatus.MUTED
        assert not db.get_event(blacklisted.id).blacklisted
        for event in (blacklisted, unwatched):
            assert {node.anchor: node.status for node in db.list_reminders_for_event(event.id)} == {
                "start": ReminderStatus.SKIPPED, "end": ReminderStatus.PENDING,
            }
        assert db.get_monitoring_settings().model_dump() == cleared


@pytest.mark.asyncio
async def test_sync_already_fetching_observes_settings_before_inserting(tmp_path, monkeypatch) -> None:
    path = tmp_path / "running-sync.db"
    db = Database(path)
    app = create_app(AppConfig(watched_games=[STAR_RAIL, GENSHIN]), db=db, enable_scheduler=False)
    sync_config = AppConfig(
        watched_games=[STAR_RAIL, GENSHIN], sources=[SourceConfig(id="feed", type="test")],
    )
    started = asyncio.Event()
    finish_fetch = asyncio.Event()
    end = utc_now() + timedelta(days=1)

    class Source:
        async def fetch(self, client, *, existing_events):
            started.set()
            await finish_fetch.wait()
            return [
                RawEvent(source_id="feed", external_key=key, game=game, title=title, end_time=end)
                for key, game, title in (
                    ("removed", GENSHIN, "不再监测的活动"),
                    ("blocked", STAR_RAIL, "货币战争•入画奇航"),
                    ("allowed", STAR_RAIL, "新的限时活动"),
                )
            ]

    monkeypatch.setattr("ger.sync.create_source", lambda *_: Source())
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        sync_task = asyncio.create_task(run_sync(Database(path), sync_config, client=client))
        await asyncio.wait_for(started.wait(), timeout=5)
        try:
            saved = await client.put(SETTINGS_URL, json={
                "watched_games": [STAR_RAIL], "event_blacklist": {STAR_RAIL: ["货币战争"]},
            })
            assert saved.status_code == 200
        finally:
            finish_fetch.set()
        report = await sync_task

    assert report.sources[0].skipped_filtered == 2
    assert [event.external_key for event in db.list_events()] == ["allowed"]


@pytest.mark.asyncio
async def test_failed_settings_save_rolls_back_reminder_changes(tmp_path, monkeypatch) -> None:
    config = AppConfig(api=ApiConfig(auth_token=""), reminders=ReminderRuleConfig(start_offsets=["0m"]))
    db = Database(tmp_path / "rollback.db")
    event = db.create_manual_event(game=GENSHIN, title="现有活动", start_time=utc_now() + timedelta(days=1))
    rebuild_reminders_for_event(db, config, event)
    app = create_app(config, db=db, enable_scheduler=False)

    def fail_reconciliation(*args, **kwargs):
        raise RuntimeError("simulated database write failure")

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://testserver"
    ) as client:
        monkeypatch.setattr("ger.reminders.reconcile_end_only_reminders", fail_reconciliation)
        response = await client.put(SETTINGS_URL, json={"watched_games": [STAR_RAIL], "event_blacklist": {}})
        assert response.status_code == 500

    assert db.get_monitoring_settings() is None
    assert config.watched_games == []
    assert db.get_event(event.id).status == EventStatus.ACTIVE
    assert [reminder.status for reminder in db.list_reminders_for_event(event.id)] == [ReminderStatus.PENDING]

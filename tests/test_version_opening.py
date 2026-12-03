"""Tests for resolving version-relative opening times during source sync."""

from __future__ import annotations

import json

import httpx
import pytest

from ger.config import AppConfig, LLMProviderConfig, NotifierConfig, SearchProviderConfig, SourceConfig
from ger.db import Database
from ger.models import RawEvent
from ger.sources.base import build_stable_event_key
from ger.sync import run_sync
from ger.time_utils import parse_iso_datetime


def _completion(value) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(value)}}]})


@pytest.mark.asyncio
async def test_native_version_search_updates_original_event_and_survives_lookup_failure(tmp_path) -> None:
    game = "崩坏：星穹铁道"
    activity_url = "https://official.example/activity"
    version_url = "https://official.example/update"
    deadline = "2099-05-05T04:00:00+08:00"
    now = parse_iso_datetime("2099-05-01T12:00:00+08:00")
    source = SourceConfig(
        id="native", type="ai_collector", options={"game": game, "llm_provider": "deepseek"}
    )
    config = AppConfig(
        sources=[source],
        watched_games=[game],
        event_blacklist={game: ["货币战争"]},
        llm_providers=[LLMProviderConfig(
            id="deepseek", type="openai_compat", model="mock", api_key="test", use_deepseek_search=True
        )],
        notifiers=[NotifierConfig(id="ntfy", type="ntfy", server="https://ntfy.example", topic="test")],
    )
    db = Database(tmp_path / "versions.db")
    original, _ = db.upsert_from_source(RawEvent(
        source_id=source.id,
        external_key=build_stable_event_key(game, "ingame_event", "跨月活动", "2099-04"),
        game=game,
        title="跨月活动",
        start_time=parse_iso_datetime("2099-04-01T00:00:00+08:00"),
        end_time=parse_iso_datetime(deadline),
        url=activity_url,
        needs_review=True,
    ))
    opening_searches = []
    notifications = []
    result = "estimated"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.host == "ntfy.example":
            notifications.append(body)
            return httpx.Response(200, json={"id": "sent"})

        prompt = body["messages"][-1]["content"]
        if "tools" in body:
            if prompt.startswith("请联网搜索："):
                assert game in prompt and "4.0" in prompt and "国服" in prompt
                opening_searches.append(result)
                if result == "unavailable":
                    return httpx.Response(503)
            return httpx.Response(200, json={"choices": [{"message": {
                "content": "4.0版本更新维护预计5小时",
                "server_tool_calls": [{"calls": [{
                    "type": "deepseek_web_search", "status": "completed",
                    "sources": [{"url": version_url}],
                }]}],
            }}]})

        if prompt.startswith("游戏："):
            assert version_url in prompt
            opening = {
                "game": game, "region": "cn", "version": "4.0", "url": version_url,
                "kind": "maintenance", "time": "2099-04-30T06:00:00+08:00",
                "maintenance_minutes": 300,
            }
            actual = {**opening, "kind": "actual", "time": "2099-04-30T10:47:00+08:00"}
            candidates = [
                opening,
                {**actual, "version": "4.10"},
                {**actual, "region": "global"},
                {**actual, "url": "https://unseen.example/update"},
            ]
            if result == "actual":
                candidates.append(actual)
            return _completion({"openings": candidates})

        relative = {"start_after_version": "4.0", "end_time": deadline, "url": activity_url}
        return _completion({"events": [
            {**relative, "title": "跨月活动"},
            {**relative, "title": "截止待查活动", "needs_review": True},
            {"title": "时间明确活动", "start_time": deadline, "end_time": "2099-05-10T04:00:00+08:00"},
            {**relative, "title": "货币战争•入画奇航", "start_after_version": "9.9"},
        ]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await run_sync(db, config, client=client, now=now)
        assert report.sources[0].ok and report.sources[0].needs_review == 1
        events = {event.title: event for event in db.list_events(include_past=True)}
        assert set(events) == {"跨月活动", "截止待查活动", "时间明确活动"}
        event = events["跨月活动"]
        assert event.id == original.id and not event.needs_review
        assert event.start_time == parse_iso_datetime("2099-04-30T11:00:00+08:00")
        assert event.end_time == parse_iso_datetime(deadline) and event.url == activity_url
        assert event.notes and "预计开服" in event.notes and version_url in event.notes
        assert events["截止待查活动"].needs_review
        assert events["时间明确活动"].start_time == parse_iso_datetime(deadline)

        result = "actual"
        await run_sync(db, config, client=client, now=now)
        actual = db.get_event(original.id)
        assert actual is not None and actual.start_time == parse_iso_datetime("2099-04-30T10:47:00+08:00")
        assert actual.notes and "实际开服" in actual.notes

        for result in ("unavailable", "estimated"):
            report = await run_sync(db, config, client=client, now=now)
            assert report.sources[0].ok
            assert db.get_event(original.id).start_time == actual.start_time

    assert opening_searches == ["estimated", "actual", "unavailable", "estimated"]
    assert notifications == []


@pytest.mark.asyncio
async def test_external_version_search_keeps_deadline_when_opening_cannot_be_confirmed(tmp_path) -> None:
    deadline = "2099-06-01T12:00:00+08:00"
    version_url = "https://official.example/version"
    game = "鸣潮"
    version_queries = []
    config = AppConfig(
        llm_providers=[LLMProviderConfig(id="llm", type="openai_compat", model="mock", api_key="test")],
        search_providers=[SearchProviderConfig(id="tavily", type="tavily", api_key="test")],
        sources=[SourceConfig(id="external", type="ai_collector", options={
            "game": game, "llm_provider": "llm", "search_providers": ["tavily"],
        })],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.host == "api.tavily.com":
            if "4.1" in body["query"]:
                version_queries.append(body["query"])
            return httpx.Response(200, json={"results": [{"url": version_url, "content": "公告"}]})
        if body["messages"][-1]["content"].startswith("游戏："):
            evidence = {"game": game, "region": "cn", "version": "4.1", "url": version_url}
            return _completion({"openings": [
                {**evidence, "kind": "actual", "time": "2099-05-01"},
                {**evidence, "kind": "scheduled", "time": "2099-05-01T12:00:00"},
                {**evidence, "kind": "maintenance", "time": "2099-05-01T06:00:00+08:00"},
                {**evidence, "kind": "actual", "time": deadline},
            ]})
        assert "start_after_version" in body["response_format"]["json_schema"]["schema"][
            "properties"
        ]["events"]["items"]["properties"]
        return _completion({"events": [
            {"title": "版本活动", "start_after_version": "4.1", "end_time": deadline},
        ]})

    db = Database(tmp_path / "external.db")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await run_sync(db, config, client=client)
    assert report.sources[0].ok and report.sources[0].needs_review == 1
    [event] = db.list_events(include_past=True, needs_review=True)
    assert event.start_time is None and event.end_time == parse_iso_datetime(deadline)
    assert {reminder.anchor for reminder in db.list_reminders_for_event(event.id)} == {"end"}
    assert len(version_queries) == 1 and "国服" in version_queries[0]

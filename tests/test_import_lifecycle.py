"""Import callbacks that overlap a search or arrive after a retry."""

import asyncio
from unittest.mock import AsyncMock, call

import httpx
import pytest

from app.webhooks import handlers as H, router

REPORT = {"notification_type": "ISSUE_REPORTED", "issue": {"issue_id": 101}}
MOVIE = {"eventType": "Download", "movie": {"id": 12}, "movieFile": {"id": 99}, "downloadId": "abc"}


@pytest.fixture
def movies(import_client, monkeypatch):
    media = {"mediaType": "movie", "tmdbId": 555, "serviceId": 0, "serviceId4k": 1}
    monkeypatch.setattr(H, "_COOLDOWN", {})
    monkeypatch.setattr(H.cfg, "WEBHOOK_SHARED_SECRET", None)
    monkeypatch.setattr(H.cfg, "ISSUE_TYPE_AS_BUCKET", False)
    monkeypatch.setattr(H.cfg, "BLOCKLIST_ON_REPLACE", False)
    monkeypatch.setattr(H, "jelly_fetch_issue", AsyncMock(return_value={"media": media}))
    monkeypatch.setattr(H, "jelly_last_human_comment", AsyncMock(return_value="4k no audio"))
    monkeypatch.setattr(H.R, "get_movie_by_tmdb", AsyncMock(return_value=MOVIE["movie"]))
    monkeypatch.setattr(H.R, "delete_moviefiles", AsyncMock(return_value=1))
    monkeypatch.setattr(H.R, "trigger_search_movie", AsyncMock())
    return import_client


@pytest.mark.parametrize("arrival", ["reply", "import"])
def test_webhook_during_search(movies, monkeypatch, arrival):
    monkeypatch.setattr(H, "jelly_last_human_comment", AsyncMock(side_effect=["1080p no audio", "4k no audio"]))

    async def run():
        monkeypatch.setattr(router, "_headless", asyncio.Lock())
        started, release = asyncio.Event(), asyncio.Event()

        async def search(*_args, **_kwargs):
            started.set()
            await release.wait()

        monkeypatch.setattr(H.R, "trigger_search_movie", AsyncMock(side_effect=search))
        transport = httpx.ASGITransport(app=movies.app)
        async with httpx.AsyncClient(transport=transport, base_url=movies.base_url) as client:
            first = asyncio.create_task(client.post("/webhook/jellyseerr", json=REPORT))
            await asyncio.wait_for(started.wait(), timeout=2)
            if arrival == "reply":
                reply = {**REPORT, "notification_type": "ISSUE_COMMENT"}
                second = asyncio.create_task(client.post("/webhook/jellyseerr", json=reply))
            else:
                second = asyncio.create_task(client.post("/webhook/radarr/0", json=MOVIE))
            await asyncio.sleep(0)
            release.set()
            for response in await asyncio.gather(first, second):
                response.raise_for_status()
            if arrival == "reply":
                await client.post("/webhook/radarr/0", json=MOVIE)

    asyncio.run(run())
    H.R.delete_moviefiles.assert_awaited_once_with(12, instance=0)
    H.R.trigger_search_movie.assert_awaited_once_with(12, instance=0)
    H.jelly_close.assert_awaited_once_with(101)


def test_reopened_issue_can_change_library_without_moving_other_reports(movies):
    for issue in (101, 102):
        H._register_pending_movie_import(12, issue, "HD")
    movies.post("/webhook/jellyseerr", json={**REPORT, "notification_type": "ISSUE_REOPENED"})
    H.R.trigger_search_movie.assert_awaited_once_with(12, instance=1)
    movies.post("/webhook/radarr/0", json=MOVIE)
    H.jelly_close.assert_awaited_once_with(102)
    movies.post("/webhook/radarr/1", json={**MOVIE, "downloadId": "xyz"})
    assert H.jelly_close.await_args_list == [call(102), call(101)]


@pytest.mark.parametrize("kind", ["movie", "episode", "group"])
def test_repeat_import_retries_failed_close_only(import_client, kind, monkeypatch):
    if kind == "movie":
        H._register_pending_movie_import(12, 101, "Film", instance=1)
        path, body = "/webhook/radarr/1", MOVIE
    else:
        if kind == "group":
            H._register_pending_import_group(12, 1, [1, 3], 101, "Series", "Season 1", instance=1)
        else:
            H._register_pending_import(12, 1, 1, 101, "Series", instance=1)
        path = "/webhook/sonarr/1"
        body = {"eventType": "Download", "series": {"id": 12}, "downloadId": "abc",
                "episodeFile": {"id": 99},
                "episodes": [{"seasonNumber": 1, "episodeNumber": n} for n in (1, 3)]}

    monkeypatch.setattr(H, "COMMENT_ON_ACTION", True)
    monkeypatch.setattr(H, "jelly_comment", AsyncMock())
    monkeypatch.setattr(H, "jelly_close", AsyncMock(side_effect=[False, True]))
    for _ in range(3):
        import_client.post(path, json=body).raise_for_status()
    assert H.jelly_close.await_args_list == [call(101), call(101)]
    H.jelly_comment.assert_awaited_once()


def test_reopen_without_keywords_drops_old_confirmation(movies, monkeypatch):
    H._register_pending_movie_import(12, 101, "HD")
    monkeypatch.setattr(H, "jelly_last_human_comment", AsyncMock(return_value="actually the 4k copy"))
    movies.post("/webhook/jellyseerr", json={**REPORT, "notification_type": "ISSUE_REOPENED"})
    movies.post("/webhook/radarr/0", json=MOVIE)
    H.jelly_close.assert_not_awaited()
    H.R.trigger_search_movie.assert_not_awaited()

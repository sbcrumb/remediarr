"""Import confirmations for servers which share local movie and series IDs."""

import asyncio
from unittest.mock import AsyncMock, call

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services.arr_instances import ArrInstance
from app.webhooks import handlers as H
from app.webhooks.router import router


@pytest.fixture
def client(monkeypatch):
    for key in ("_PENDING_IMPORTS", "_PENDING_MOVIE_IMPORTS", "_PENDING_IMPORT_GROUPS",
                "_EXTRA_IMPORTS", "_MEDIA_COOLDOWN"):
        monkeypatch.setattr(H, key, {})
    for manager in (H.R, H.S):
        monkeypatch.setattr(manager, "_INSTANCES", {
            0: ArrInstance(0, "https://hd/api/v3", {"X-Api-Key": "hd"}, 60),
            1: ArrInstance(1, "https://uhd/api/v3", {"X-Api-Key": "uhd"}, 60),
        })
    monkeypatch.setattr(H.cfg, "CONFIRM_REPLACEMENT_IMPORT", True)
    monkeypatch.setattr(H.cfg, "WEBHOOK_HEADER_NAME", None)
    monkeypatch.setattr(H, "CLOSE_ISSUES", True)
    monkeypatch.setattr(H, "COMMENT_ON_ACTION", False)
    monkeypatch.setattr(H, "jelly_close", AsyncMock(return_value=True))
    monkeypatch.setattr(H, "notify", AsyncMock())
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


MOVIE = {"eventType": "Download", "movie": {"id": 12}}


def episodes(*numbers):
    return {"eventType": "Download", "series": {"id": 12},
            "episodes": [{"seasonNumber": 1, "episodeNumber": n} for n in numbers]}


@pytest.mark.parametrize("service", ["sonarr", "radarr"])
def test_numbered_webhook_checks_auth_and_instance(client, monkeypatch, service):
    monkeypatch.setattr(H.cfg, "WEBHOOK_HEADER_NAME", "Authorization")
    monkeypatch.setattr(H.cfg, "WEBHOOK_HEADER_VALUE", "s3cret")
    path = f"/webhook/{service}"
    body = {"eventType": "Test"}
    assert client.post(path + "/1", json=body).status_code == 401
    client.headers["Authorization"] = "s3cret"
    assert client.post(path + "/9", json=body).status_code == 404
    for suffix in ("", "/0", "/1"):
        assert client.post(path + suffix, json=body).status_code == 200


def test_movie_search_and_import_are_per_instance(client, monkeypatch):
    monkeypatch.setattr(H.R, "delete_moviefiles", AsyncMock(return_value=1))
    monkeypatch.setattr(H.R, "trigger_search_movie", AsyncMock())
    for issue, instance in [(101, 0), (102, 1), (103, 1)]:
        asyncio.run(H._handle_movie(issue, MOVIE["movie"], "video", instance=instance))

    assert H.R.trigger_search_movie.await_args_list == [call(12, instance=0), call(12, instance=1)]
    assert client.post("/webhook/radarr", json=MOVIE).status_code == 200
    H.jelly_close.assert_not_awaited()
    for _ in range(2):
        client.post("/webhook/radarr/1", json=MOVIE)
    assert H.jelly_close.await_args_list == [call(102), call(103)]
    client.post("/webhook/radarr/0", json=MOVIE)
    assert H.jelly_close.await_args_list == [call(102), call(103), call(101)]


def test_legacy_url_uses_sender_address_or_unique_pending_match(client):
    H._register_pending_movie_import(12, 101, "HD")
    H._register_pending_movie_import(12, 102, "UHD", instance=1)
    for _ in range(2):
        client.post("/webhook/radarr", json={**MOVIE, "applicationUrl": "https://hd/"})
    H.jelly_close.assert_awaited_once_with(101)
    client.post("/webhook/radarr", json=MOVIE)
    assert H.jelly_close.await_args_list == [call(101), call(102)]


def test_group_and_single_episode_on_different_servers(client):
    H._register_pending_import_group(12, 1, [1, 3], 101, "Series", "Season 1", instance=1)
    H._register_pending_import(12, 1, 1, 102, "Series")
    client.post("/webhook/sonarr", json=episodes(1, 3))
    H.jelly_close.assert_not_awaited()
    assert H._PENDING_IMPORT_GROUPS[101]["remaining"] == {(12, 1, 1), (12, 1, 3)}
    client.post("/webhook/sonarr/0", json=episodes(1))
    client.post("/webhook/sonarr/1", json=episodes(1))
    H.jelly_close.assert_awaited_once_with(102)
    client.post("/webhook/sonarr", json=episodes(3))
    assert H.jelly_close.await_args_list == [call(102), call(101)]


def test_reply_cannot_move_pending_issue_to_another_server(client, monkeypatch):
    H._register_pending_movie_import(12, 101, "HD")
    media = {"mediaType": "movie", "tmdbId": 555, "serviceId": 1}
    monkeypatch.setattr(H, "jelly_fetch_issue", AsyncMock(return_value={"media": media}))
    monkeypatch.setattr(H, "jelly_last_human_comment", AsyncMock(return_value="no audio"))
    monkeypatch.setattr(H.R, "get_movie_by_tmdb", AsyncMock())
    monkeypatch.setattr(H, "_COOLDOWN", {})
    response = asyncio.run(H.handle_jellyseerr({"issue": {"issue_id": 101}, "media": media}))
    assert response["detail"] == "ignored: awaiting import on another instance"
    H.R.get_movie_by_tmdb.assert_not_awaited()
    client.post("/webhook/radarr/0", json=MOVIE)
    H.jelly_close.assert_awaited_once_with(101)

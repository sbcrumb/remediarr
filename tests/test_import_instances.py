"""Import confirmations for servers which share local movie and series IDs."""

import asyncio
from unittest.mock import AsyncMock, call

import httpx
import pytest

from app.webhooks import handlers as H


@pytest.fixture
def client(import_client):
    return import_client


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


def test_legacy_url_does_not_assume_the_only_pending_server_sent_the_import(client):
    H._register_pending_movie_import(12, 101, "HD")
    H._register_pending_movie_import(12, 102, "UHD", instance=1)
    for _ in range(2):
        client.post("/webhook/radarr", json={**MOVIE, "applicationUrl": "https://hd/"})
    H.jelly_close.assert_awaited_once_with(101)
    client.post("/webhook/radarr", json=MOVIE)
    H.jelly_close.assert_awaited_once_with(101)
    client.post("/webhook/radarr", json={**MOVIE, "applicationUrl": "https://uhd"})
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
    client.post("/webhook/sonarr", json={**episodes(3), "applicationUrl": "https://uhd"})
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


def test_numbered_url_rejects_conflicting_sender_and_catalogue_id(client):
    H._register_pending_movie_import(12, 101, "HD", tmdb_id=500)
    for body in ({"applicationUrl": "https://uhd"}, {"movie": {"id": 12, "tmdbId": 501}}):
        client.post("/webhook/radarr/0", json={**MOVIE, **body}).raise_for_status()
    H.jelly_close.assert_not_awaited()
    client.post("/webhook/radarr/0", json={"eventType": "Download", "movie": {"id": 12, "tmdbId": 500}})
    H.jelly_close.assert_awaited_once_with(101)


@pytest.mark.parametrize("names,expected", [
    (["HD", "UHD"], [call(102)]),
    (["UHD", "UHD"], []),
    ([None, "UHD"], []),
    (["HD", None], []),
])
def test_legacy_name_requires_a_unique_match(client, monkeypatch, names, expected):
    H._register_pending_import(12, 1, 1, 101, "HD")
    H._register_pending_import(12, 1, 1, 102, "UHD", instance=1)
    seen = []

    async def status(self, url, headers):
        seen.append((url, headers["X-Api-Key"]))
        name = names[0 if url.startswith("https://hd/") else 1]
        return httpx.Response(200 if name else 503, request=httpx.Request("GET", url),
                              json={"instanceName": name})

    monkeypatch.setattr(httpx.AsyncClient, "get", status)
    client.post("/webhook/sonarr", json={**episodes(1), "instanceName": "UHD",
                                         "applicationUrl": "https://public.example/sonarr"}).raise_for_status()
    assert H.jelly_close.await_args_list == expected
    assert sorted(seen) == [("https://hd/api/v3/system/status", "hd"),
                            ("https://uhd/api/v3/system/status", "uhd")]


@pytest.mark.parametrize("service", ["radarr", "sonarr"])
@pytest.mark.parametrize("other,matched", [
    (None, True), (99, True), (12, False), (TimeoutError(), False),
])
def test_legacy_catalogue_lookup_checks_even_servers_without_pending_issues(
        client, monkeypatch, service, other, matched):
    if service == "radarr":
        manager, lookup, field = H.R, "get_movie_by_tmdb", "tmdbId"
        H._register_pending_movie_import(12, 101, "HD", tmdb_id=500)
        body = {**MOVIE, "movie": {"id": 12, field: 500}}
    else:
        manager, lookup, field = H.S, "get_series_by_tvdb", "tvdbId"
        H._register_pending_import(12, 1, 1, 101, "HD", tvdb_id=500)
        body = {**episodes(1), "series": {"id": 12, field: 500}}
    result = {"id": other, field: 500} if isinstance(other, int) else other
    resolver = AsyncMock(side_effect=[{"id": 12, field: 500}, result])
    monkeypatch.setattr(manager, lookup, resolver)
    client.post(f"/webhook/{service}", json=body).raise_for_status()
    assert resolver.await_args_list == [call(500, instance=0), call(500, instance=1)]
    assert H.jelly_close.await_args_list == ([call(101)] if matched else [])


def test_repeat_import_complete_cannot_close_a_new_issue_or_skip_another_episode(client):
    H._register_pending_import(12, 1, 1, 101, "HD")
    event = {"downloadId": "pack", "applicationUrl": "https://hd"}
    client.post("/webhook/sonarr/0", json={**episodes(1), **event})
    H._register_pending_import(12, 1, 1, 102, "UHD", instance=1)
    H._register_pending_import(12, 1, 1, 103, "HD")
    H._register_pending_import(12, 1, 3, 104, "HD")
    client.post("/webhook/sonarr", json={**episodes(1, 3), **event})
    assert H.jelly_close.await_args_list == [call(101), call(104)]
    client.post("/webhook/sonarr/1", json={**episodes(1), "downloadId": "pack"})
    client.post("/webhook/sonarr/0", json={**episodes(1), "downloadId": "new"})
    assert H.jelly_close.await_args_list == [call(101), call(104), call(102), call(103)]


def test_regrab_of_same_download_with_new_file_id(client):
    for issue, file_id in [(101, 13), (102, 14)]:
        H._register_pending_movie_import(12, issue, "Movie")
        client.post("/webhook/radarr/0", json={**MOVIE, "movieFile": {"id": file_id}, "downloadId": "abc"})
    assert H.jelly_close.await_args_list == [call(101), call(102)]


def test_conflicting_name_cannot_redirect_numbered_url(client, monkeypatch):
    status = AsyncMock(return_value="hd")
    monkeypatch.setattr(H.import_matching, "_instance_name", status)
    H._register_pending_movie_import(12, 101, "HD")
    client.post("/webhook/radarr/0", json={**MOVIE, "instanceName": "UHD"})
    H.jelly_close.assert_not_awaited()


def test_import_complete_with_several_files_only_advances_new_episodes(client):
    H._register_pending_import(12, 1, 1, 101, "HD")
    client.post("/webhook/sonarr/0", json={**episodes(1), "episodeFile": {"id": 51}})
    H._register_pending_import(12, 1, 1, 102, "HD")
    H._register_pending_import(12, 1, 3, 103, "HD")
    client.post("/webhook/sonarr/0", json={**episodes(1, 3), "episodeFiles": [{"id": 51}, {"id": 52}]})
    assert H.jelly_close.await_args_list == [call(101), call(103)]


@pytest.mark.parametrize("service", ["radarr", "sonarr"])
@pytest.mark.parametrize("numbered", [0, 1])
def test_shared_and_numbered_urls_work_together(client, service, numbered):
    for index in (0, 1):
        if service == "radarr":
            H._register_pending_movie_import(12, 101 + index, "Movie", instance=index)
            body = MOVIE
        else:
            H._register_pending_import(12, 1, 1, 101 + index, "Series", instance=index)
            body = episodes(1)

    path = f"/webhook/{service}"
    client.post(f"{path}/{numbered}", json=body).raise_for_status()
    H.jelly_close.assert_awaited_once_with(101 + numbered)
    shared = 1 - numbered
    address = ["https://hd", "https://uhd"][shared]
    client.post(path, json={**body, "applicationUrl": address}).raise_for_status()
    assert H.jelly_close.await_args_list == [call(101 + numbered), call(101 + shared)]

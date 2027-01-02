"""Import confirmations when HD and 4K servers share local IDs."""

import asyncio
from collections import OrderedDict
from unittest.mock import AsyncMock, call

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services.arr_instances import ArrInstance
from app.webhooks import handlers as H, import_matching, router

SERVERS = ("hd", "uhd")
MOVIE = {"eventType": "Download", "movie": {"id": 12}}
IMPORTED = {**MOVIE, "movieFile": {"id": 99}, "downloadId": "abc"}
SERIES = {"id": 12, "tvdbId": 51, "title": "Series"}
REPORT = {"notification_type": "ISSUE_REPORTED", "issue": {"issue_id": 101}}
REOPENED = {**REPORT, "notification_type": "ISSUE_REOPENED"}


def episodes(*numbers):
    return {"eventType": "Download", "series": {"id": 12},
            "episodes": [{"seasonNumber": 1, "episodeNumber": n} for n in numbers]}


def register(service, issue, instance=0, title=None, catalogue_id=None):
    title = title or SERVERS[instance].upper()
    if service == "radarr":
        H._register_pending_movie_import(12, issue, title, instance, tmdb_id=catalogue_id)
    else:
        H._register_pending_import(12, 1, 1, issue, title, instance, tvdb_id=catalogue_id)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(import_matching, "_recent", OrderedDict())
    monkeypatch.setattr(import_matching, "_pending_closures", OrderedDict())
    for key in ("_PENDING_IMPORTS", "_PENDING_MOVIE_IMPORTS", "_PENDING_IMPORT_GROUPS", "_EXTRA_IMPORTS",
                "_PENDING_INSTANCE_CLARIFICATION", "_COOLDOWN", "_MEDIA_COOLDOWN"):
        monkeypatch.setattr(H, key, {})
    servers = {i: ArrInstance(i, f"https://{host}/api/v3", {"X-Api-Key": host}, 60)
               for i, host in enumerate(SERVERS)}
    for manager in (H.R, H.S):
        monkeypatch.setattr(manager, "_INSTANCES", servers.copy())
    monkeypatch.setattr(H.cfg, "CONFIRM_REPLACEMENT_IMPORT", True)
    for setting in ("WEBHOOK_HEADER_NAME", "WEBHOOK_SHARED_SECRET"):
        monkeypatch.setattr(H.cfg, setting, None)
    for setting in ("ISSUE_TYPE_AS_BUCKET", "BLOCKLIST_ON_REPLACE"):
        monkeypatch.setattr(H.cfg, setting, False)
    monkeypatch.setattr(H, "CLOSE_ISSUES", True)
    monkeypatch.setattr(H, "COMMENT_ON_ACTION", False)
    monkeypatch.setattr(H, "jelly_close", AsyncMock(return_value=True))
    for name in ("jelly_comment", "notify", "jelly_fetch_issue", "jelly_last_human_comment"):
        monkeypatch.setattr(H, name, AsyncMock())
    app = FastAPI()
    app.include_router(router.router)
    return TestClient(app)


@pytest.fixture
def post(client):
    """Send a webhook and optionally check all Seerr closures so far, in order."""
    def send(path, body, *, closed=None, repeat=1, **fields):
        for _ in range(repeat):
            response = client.post(f"/webhook/{path}", json={**body, **fields})
            assert response.status_code == 200, response.text
        if closed is not None:
            assert H.jelly_close.await_args_list == [call(issue) for issue in closed]
    return send


class TestWebhookRouting:
    @pytest.mark.parametrize("service", ["sonarr", "radarr"])
    def test_numbered_webhook_checks_auth_and_instance(self, client, monkeypatch, service):
        monkeypatch.setattr(H.cfg, "WEBHOOK_HEADER_NAME", "Authorization")
        monkeypatch.setattr(H.cfg, "WEBHOOK_HEADER_VALUE", "s3cret")
        path, body = f"/webhook/{service}", {"eventType": "Test"}
        assert client.post(path + "/1", json=body).status_code == 401
        client.headers["Authorization"] = "s3cret"
        assert client.post(path + "/9", json=body).status_code == 404
        for suffix in ("", "/0", "/1"):
            assert client.post(path + suffix, json=body).status_code == 200

    @pytest.mark.parametrize("service", ["radarr", "sonarr"])
    @pytest.mark.parametrize("numbered", [0, 1])
    def test_shared_and_numbered_urls_work_together(self, post, service, numbered):
        for index in (0, 1):
            register(service, 101 + index, index, "Movie" if service == "radarr" else "Series")
        body = MOVIE if service == "radarr" else episodes(1)
        post(f"{service}/{numbered}", body, closed=[101 + numbered])
        shared = 1 - numbered
        post(service, body, applicationUrl=f"https://{SERVERS[shared]}", closed=[101 + numbered, 101 + shared])

    def test_legacy_url_does_not_assume_the_only_pending_server_sent_the_import(self, post):
        register("radarr", 101)
        register("radarr", 102, 1)
        post("radarr", MOVIE, applicationUrl="https://hd/", repeat=2, closed=[101])
        post("radarr", MOVIE, closed=[101])
        post("radarr", MOVIE, applicationUrl="https://uhd", closed=[101, 102])

    def test_numbered_url_rejects_conflicting_sender_and_catalogue_id(self, post):
        register("radarr", 101, catalogue_id=500)
        post("radarr/0", MOVIE, applicationUrl="https://uhd", closed=[])
        post("radarr/0", MOVIE, movie={"id": 12, "tmdbId": 501}, closed=[])
        post("radarr/0", MOVIE, movie={"id": 12, "tmdbId": 500}, closed=[101])

    def test_conflicting_name_cannot_redirect_numbered_url(self, post, monkeypatch):
        monkeypatch.setattr(import_matching, "_instance_name", AsyncMock(return_value="hd"))
        register("radarr", 101)
        post("radarr/0", MOVIE, instanceName="UHD", closed=[])

    @pytest.mark.parametrize("names,expected", [
        (["HD", "UHD"], [102]), (["UHD", "UHD"], []), ([None, "UHD"], []), (["HD", None], []),
    ])
    def test_legacy_name_requires_a_unique_match(self, post, monkeypatch, names, expected):
        seen = []

        async def status(self, url, headers):
            seen.append((url, headers["X-Api-Key"]))
            name = names[SERVERS.index(httpx.URL(url).host)]
            return httpx.Response(200 if name else 503, request=httpx.Request("GET", url), json={"instanceName": name})

        monkeypatch.setattr(httpx.AsyncClient, "get", status)
        register("sonarr", 101)
        register("sonarr", 102, 1)
        post("sonarr", episodes(1), instanceName="UHD", applicationUrl="https://public.example/sonarr", closed=expected)
        assert sorted(seen) == [(f"https://{host}/api/v3/system/status", host) for host in SERVERS]

    @pytest.mark.parametrize("service", ["radarr", "sonarr"])
    @pytest.mark.parametrize("other,matched", [(None, True), (99, True), (12, False), (TimeoutError(), False)])
    def test_legacy_catalogue_lookup_checks_even_servers_without_pending_issues(
        self, post, monkeypatch, service, other, matched
    ):
        register(service, 101, catalogue_id=500)
        if service == "radarr":
            manager, lookup, field = H.R, "get_movie_by_tmdb", "tmdbId"
            body = {**MOVIE, "movie": {"id": 12, field: 500}}
        else:
            manager, lookup, field = H.S, "get_series_by_tvdb", "tvdbId"
            body = {**episodes(1), "series": {"id": 12, field: 500}}
        result = {"id": other, field: 500} if isinstance(other, int) else other
        resolver = AsyncMock(side_effect=[{"id": 12, field: 500}, result])
        monkeypatch.setattr(manager, lookup, resolver)
        post(service, body, closed=[101] if matched else [])
        assert resolver.await_args_list == [call(500, instance=0), call(500, instance=1)]


class TestImportConfirmation:
    def test_group_and_single_episode_on_different_servers(self, post):
        H._register_pending_import_group(12, 1, [1, 3], 101, "Series", "Season 1", instance=1)
        register("sonarr", 102, title="Series")
        post("sonarr", episodes(1, 3), closed=[])
        assert H._PENDING_IMPORT_GROUPS[101]["remaining"] == {(12, 1, 1), (12, 1, 3)}
        post("sonarr/0", episodes(1), closed=[102])
        post("sonarr/1", episodes(1), closed=[102])
        post("sonarr", episodes(3), applicationUrl="https://uhd", closed=[102, 101])

    def test_repeat_import_complete_cannot_close_a_new_issue_or_skip_another_episode(self, post):
        event = {"downloadId": "pack", "applicationUrl": "https://hd"}
        register("sonarr", 101)
        post("sonarr/0", episodes(1), closed=[101], **event)
        register("sonarr", 102, 1)
        register("sonarr", 103)
        H._register_pending_import(12, 1, 3, 104, "HD")
        post("sonarr", episodes(1, 3), closed=[101, 104], **event)
        post("sonarr/1", episodes(1), downloadId="pack", closed=[101, 104, 102])
        post("sonarr/0", episodes(1), downloadId="new", closed=[101, 104, 102, 103])

    def test_import_complete_with_several_files_only_advances_new_episodes(self, post):
        register("sonarr", 101)
        post("sonarr/0", episodes(1), episodeFile={"id": 51}, closed=[101])
        register("sonarr", 102)
        H._register_pending_import(12, 1, 3, 103, "HD")
        post("sonarr/0", episodes(1, 3), episodeFiles=[{"id": 51}, {"id": 52}], closed=[101, 103])

    def test_regrab_of_same_download_with_new_file_id(self, post):
        for issue, file_id in [(101, 13), (102, 14)]:
            register("radarr", issue, title="Movie")
            post("radarr/0", MOVIE, movieFile={"id": file_id}, downloadId="abc")
        assert H.jelly_close.await_args_list == [call(101), call(102)]

    @pytest.mark.parametrize("kind", ["movie", "episode", "group"])
    def test_repeat_import_retries_failed_close_only(self, post, kind, monkeypatch):
        service = "radarr" if kind == "movie" else "sonarr"
        if kind == "group":
            H._register_pending_import_group(12, 1, [1, 3], 101, "Series", "Season 1", instance=1)
        else:
            register(service, 101, 1, "Film" if kind == "movie" else "Series")
        body = IMPORTED if kind == "movie" else {**episodes(1, 3), "episodeFile": {"id": 99}, "downloadId": "abc"}
        monkeypatch.setattr(H, "COMMENT_ON_ACTION", True)
        monkeypatch.setattr(H, "jelly_close", AsyncMock(side_effect=[False, True]))
        post(f"{service}/1", body, closed=[101])
        assert not H.pending_imports(service, 1)
        assert not H._PENDING_IMPORT_GROUPS
        notifications = H.notify.await_count
        post(f"{service}/1", body, repeat=2, closed=[101, 101])
        H.jelly_comment.assert_awaited_once()
        assert H.notify.await_count == notifications

    def test_close_retry_requires_the_original_import(self, post, monkeypatch):
        register("radarr", 101, 1, catalogue_id=500)
        register("radarr", 102, 1, catalogue_id=500)
        monkeypatch.setattr(H, "jelly_close", AsyncMock(side_effect=[False, True, True]))
        post("radarr/1", IMPORTED, closed=[101, 102])
        post("radarr/0", IMPORTED, closed=[101, 102])
        post("radarr/1", IMPORTED, movie={"id": 12, "tmdbId": 501}, closed=[101, 102])
        post("radarr/1", IMPORTED, movieFile={"id": 100}, closed=[101, 102])
        post("radarr", IMPORTED, applicationUrl="https://uhd", repeat=2, closed=[101, 102, 101])

    def test_close_retry_expires_with_the_import(self, post, monkeypatch):
        register("sonarr", 101)
        monkeypatch.setattr(H, "jelly_close", AsyncMock(return_value=False))
        post("sonarr/0", episodes(1), downloadId="pack", closed=[101])
        later = import_matching.monotonic() + 3601
        monkeypatch.setattr(import_matching, "monotonic", lambda: later)
        post("sonarr/0", episodes(1), downloadId="pack", closed=[101])


class TestMovieReports:
    @pytest.fixture(autouse=True)
    def movies(self, client, monkeypatch):
        media = {"mediaType": "movie", "tmdbId": 555, "serviceId": 0, "serviceId4k": 1}
        H.jelly_fetch_issue.return_value = {"media": media}
        H.jelly_last_human_comment.return_value = "4k no audio"
        monkeypatch.setattr(H.R, "get_movie_by_tmdb", AsyncMock(return_value=MOVIE["movie"]))
        monkeypatch.setattr(H.R, "delete_moviefiles", AsyncMock(return_value=1))
        monkeypatch.setattr(H.R, "trigger_search_movie", AsyncMock())
        return client

    def test_movie_search_and_import_are_per_instance(self, post):
        for issue, instance in [(101, 0), (102, 1), (103, 1)]:
            asyncio.run(H._handle_movie(issue, MOVIE["movie"], "video", instance=instance))
        assert H.R.trigger_search_movie.await_args_list == [call(12, instance=0), call(12, instance=1)]
        post("radarr", MOVIE, closed=[])
        post("radarr/1", MOVIE, repeat=2, closed=[102, 103])
        post("radarr/0", MOVIE, closed=[102, 103, 101])

    @pytest.mark.parametrize("evict", [False, True])
    def test_failed_close_does_not_block_a_new_search(self, post, monkeypatch, evict):
        monkeypatch.setattr(H, "jelly_close", AsyncMock(side_effect=[False, True, True]))
        asyncio.run(H._handle_movie(101, MOVIE["movie"], "video", instance=1))
        post("radarr/1", IMPORTED, closed=[101])
        if evict:
            import_matching._recent.clear()
        H._MEDIA_COOLDOWN.clear()
        asyncio.run(H._handle_movie(102, MOVIE["movie"], "video", instance=1))
        assert H.R.trigger_search_movie.await_args_list == [call(12, instance=1)] * 2
        post("radarr/1", IMPORTED, repeat=2, closed=[101, 101])
        post("radarr/1", IMPORTED, movieFile={"id": 100}, closed=[101, 101, 102])

    @pytest.mark.parametrize("notice", ["ISSUE_RESOLVED", "ISSUE_REOPENED"])
    def test_issue_status_cancels_close_retry(self, post, monkeypatch, notice):
        register("radarr", 101, 1)
        monkeypatch.setattr(H, "jelly_close", AsyncMock(return_value=False))
        post("radarr/1", IMPORTED, closed=[101])
        post("jellyseerr", REPORT, notification_type=notice, closed=[101])
        post("radarr/1", IMPORTED, closed=[101])

    def test_reply_cannot_move_pending_issue_to_another_server(self, post):
        register("radarr", 101)
        media = {"mediaType": "movie", "tmdbId": 555, "serviceId": 1}
        H.jelly_fetch_issue.return_value = {"media": media}
        H.jelly_last_human_comment.return_value = "no audio"
        response = asyncio.run(H.handle_jellyseerr({"issue": REPORT["issue"], "media": media}))
        assert response["detail"] == "ignored: awaiting import on another instance"
        H.R.get_movie_by_tmdb.assert_not_awaited()
        post("radarr/0", MOVIE, closed=[101])

    def test_reopened_issue_can_change_library_without_moving_other_reports(self, post):
        register("radarr", 101)
        register("radarr", 102)
        post("jellyseerr", REOPENED, closed=[])
        H.R.trigger_search_movie.assert_awaited_once_with(12, instance=1)
        post("radarr/0", IMPORTED, closed=[102])
        post("radarr/1", IMPORTED, downloadId="xyz", closed=[102, 101])

    def test_reopen_without_keywords_drops_old_confirmation(self, post):
        register("radarr", 101)
        H.jelly_last_human_comment.return_value = "actually the 4k copy"
        post("jellyseerr", REOPENED, closed=[])
        post("radarr/0", IMPORTED, closed=[])
        H.R.trigger_search_movie.assert_not_awaited()

    @pytest.mark.parametrize("arrival", ["reply", "import"])
    def test_webhook_during_search(self, movies, monkeypatch, arrival):
        monkeypatch.setattr(H, "jelly_last_human_comment", AsyncMock(side_effect=["1080p no audio", "4k no audio"]))

        async def run():
            monkeypatch.setattr(router, "_headless", asyncio.Lock())
            started, release = asyncio.Event(), asyncio.Event()

            async def search(*_args, **_kwargs):
                started.set()
                await release.wait()

            monkeypatch.setattr(H.R, "trigger_search_movie", AsyncMock(side_effect=search))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=movies.app), base_url=movies.base_url) as c:
                first = asyncio.create_task(c.post("/webhook/jellyseerr", json=REPORT))
                await asyncio.wait_for(started.wait(), timeout=2)
                reply = {**REPORT, "notification_type": "ISSUE_COMMENT"}
                path, body = ("jellyseerr", reply) if arrival == "reply" else ("radarr/0", IMPORTED)
                second = asyncio.create_task(c.post(f"/webhook/{path}", json=body))
                await asyncio.sleep(0)
                release.set()
                for response in await asyncio.gather(first, second):
                    response.raise_for_status()
                if arrival == "reply":
                    (await c.post("/webhook/radarr/0", json=IMPORTED)).raise_for_status()

        asyncio.run(run())
        H.R.delete_moviefiles.assert_awaited_once_with(12, instance=0)
        H.R.trigger_search_movie.assert_awaited_once_with(12, instance=0)
        H.jelly_close.assert_awaited_once_with(101)


class TestEpisodeReports:
    @pytest.fixture(autouse=True)
    def sonarr(self, client, monkeypatch):
        monkeypatch.setattr(H, "_blocklist_episodes", AsyncMock())
        rows = [{"seasonNumber": 1, "episodeNumber": ep, "id": 40 + ep, "hasFile": True} for ep in (1, 3)]
        monkeypatch.setattr(H.S, "list_episodes", AsyncMock(return_value=rows))
        for name in ("delete_episodefiles", "delete_all_episodefiles_for_season",
                     "trigger_episode_search", "trigger_season_search"):
            monkeypatch.setattr(H.S, name, AsyncMock())
        return H.S.list_episodes.return_value

    @pytest.mark.parametrize("text,ids", [("episode 1", [41]), ("episodes 1 and 3", [41, 43])])
    def test_quality_reply_preserves_selection(self, monkeypatch, text, ids):
        media = {"mediaType": "tv", "tvdbId": 51, "serviceId": 0, "serviceId4k": 1}
        H.jelly_fetch_issue.return_value = {"media": media, "problemSeason": 1, "problemEpisode": 0}
        monkeypatch.setattr(H, "jelly_last_human_comment", AsyncMock(side_effect=[f"no audio on {text}", "4K"]))
        monkeypatch.setattr(H.S, "get_series_by_tvdb", AsyncMock(return_value=SERIES))
        for _ in range(2):
            asyncio.run(H.handle_jellyseerr({"issue": REPORT["issue"]}))
        H.S.trigger_episode_search.assert_awaited_once_with(ids, instance=1)
        H.S.delete_all_episodefiles_for_season.assert_not_awaited()

    def test_episode_selection_ignores_quality_and_refuses_other_seasons(self):
        assert H._parse_episode_list_from_text("S01E01, episodes 1 and 3, 4K", 1) == [1, 3]
        with pytest.raises(ValueError):
            H._parse_episode_list_from_text("S02E03", 1)

    @pytest.mark.parametrize("comments", [True, False])
    def test_whole_season_on_cooldown(self, monkeypatch, comments):
        monkeypatch.setattr(H, "COMMENT_ON_ACTION", comments)
        for ep in (1, 3):
            H._bump_media_cooldown(("tv", 1, 12, 1, ep))
        asyncio.run(H._handle_tv_season(101, SERIES, 1, "audio", instance=1))
        if comments:
            H.jelly_comment.assert_awaited_once()
            issue, message = H.jelly_comment.await_args.args
            assert issue == 101 and "Series S01" in message and "cooldown" in message
        else:
            H.jelly_comment.assert_not_awaited()
        H.jelly_close.assert_not_awaited()
        H.S.trigger_episode_search.assert_not_awaited()
        H.S.trigger_season_search.assert_not_awaited()

    def test_cooldown_does_not_count_missing_episodes(self, monkeypatch):
        monkeypatch.setattr(H, "COMMENT_ON_ACTION", True)
        H._bump_media_cooldown(("tv", 1, 12, 1, 1))
        asyncio.run(H._handle_tv_specific_episodes(101, SERIES, 1, [1, 2], "audio", instance=1))
        H.jelly_comment.assert_not_awaited()
        H.S.trigger_episode_search.assert_not_awaited()

    def test_overlapping_reports_only_replace_fresh_episodes(self, sonarr, post):
        asyncio.run(H._handle_tv_specific_episodes(101, SERIES, 1, [1], "audio", instance=1))
        for row, issue in zip(sonarr, (102, 103)):
            row["hasFile"] = False
            asyncio.run(H._handle_tv_season(issue, SERIES, 1, "audio", instance=1))
        H.jelly_close.assert_not_awaited()
        post("sonarr/1", episodes(3), series=SERIES, closed=[])
        sonarr[1]["hasFile"] = True
        asyncio.run(H._handle_tv_season(104, SERIES, 1, "audio", instance=1))
        H.jelly_close.assert_not_awaited()
        post("sonarr/1", episodes(1), series=SERIES, closed=[101, 102, 103, 104])
        H.S.trigger_season_search.assert_not_awaited()
        assert H.S.trigger_episode_search.await_args_list == [call([41], instance=1), call([43], instance=1)]
        assert H.S.delete_episodefiles.await_args_list == [call(12, [41], instance=1), call(12, [43], instance=1)]

    @pytest.mark.parametrize("overlap", [False, True])
    def test_failed_search_withdraws_only_new_report(self, monkeypatch, overlap):
        if overlap:
            register("sonarr", 101, 1, "Series")
        for name in ("trigger_season_search", "trigger_episode_search"):
            monkeypatch.setattr(H.S, name, AsyncMock(side_effect=RuntimeError("unavailable")))
        with pytest.raises(RuntimeError, match="unavailable"):
            asyncio.run(H._handle_tv_season(102, SERIES, 1, "video", instance=1))
        assert not H._PENDING_IMPORT_GROUPS
        store = H.pending_imports("sonarr", 1)
        assert {key: entry["issue_ids"] for key, entry in store.items()} == ({(12, 1, 1): {101}} if overlap else {})

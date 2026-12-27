"""A second report must not restart an in-flight season replacement."""

import asyncio
from unittest.mock import AsyncMock, call

import pytest

from app.webhooks import handlers as H


SERIES = {"id": 12, "tvdbId": 51, "title": "Series"}


@pytest.fixture(autouse=True)
def sonarr(import_client, monkeypatch):
    monkeypatch.setattr(H, "_COOLDOWN", {})
    monkeypatch.setattr(H, "_PENDING_INSTANCE_CLARIFICATION", {})
    monkeypatch.setattr(H, "_blocklist_episodes", AsyncMock())
    monkeypatch.setattr(H.S, "list_episodes", AsyncMock(return_value=[
        {"seasonNumber": 1, "episodeNumber": ep, "id": 40 + ep, "hasFile": True}
        for ep in (1, 3)
    ]))
    for name in ("delete_episodefiles", "delete_all_episodefiles_for_season",
                 "trigger_episode_search", "trigger_season_search"):
        monkeypatch.setattr(H.S, name, AsyncMock())


@pytest.mark.parametrize("text, ids", [("episode 1", [41]), ("episodes 1 and 3", [41, 43])])
def test_quality_reply_preserves_selection(monkeypatch, text, ids):
    issue = {"media": {"mediaType": "tv", "tvdbId": 51, "serviceId": 0, "serviceId4k": 1},
             "problemSeason": 1, "problemEpisode": 0}
    monkeypatch.setattr(H.cfg, "ISSUE_TYPE_AS_BUCKET", False)
    monkeypatch.setattr(H, "jelly_fetch_issue", AsyncMock(return_value=issue))
    monkeypatch.setattr(H, "jelly_last_human_comment", AsyncMock(side_effect=[f"no audio on {text}", "4K"]))
    monkeypatch.setattr(H.S, "get_series_by_tvdb", AsyncMock(return_value=SERIES))
    payload = {"issue": {"issue_id": 101}}
    asyncio.run(H.handle_jellyseerr(payload))
    asyncio.run(H.handle_jellyseerr(payload))
    H.S.trigger_episode_search.assert_awaited_once_with(ids, instance=1)
    H.S.delete_all_episodefiles_for_season.assert_not_awaited()


def test_episode_selection_ignores_quality_and_refuses_other_seasons():
    assert H._parse_episode_list_from_text("S01E01, episodes 1 and 3, 4K", 1) == [1, 3]
    with pytest.raises(ValueError):
        H._parse_episode_list_from_text("S02E03", 1)


def test_overlapping_reports_only_replace_fresh_episodes(import_client):
    asyncio.run(H._handle_tv_specific_episodes(101, SERIES, 1, [1], "audio", instance=1))
    H.S.list_episodes.return_value[0]["hasFile"] = False
    asyncio.run(H._handle_tv_season(102, SERIES, 1, "audio", instance=1))
    H.S.list_episodes.return_value[1]["hasFile"] = False
    asyncio.run(H._handle_tv_season(103, SERIES, 1, "audio", instance=1))
    H.jelly_close.assert_not_awaited()
    payload = {"eventType": "Download", "series": SERIES}
    for ep in (3, 1):
        payload["episodes"] = [{"seasonNumber": 1, "episodeNumber": ep}]
        import_client.post("/webhook/sonarr/1", json=payload)
        if ep == 3:
            # A report during a partial import must not replace E03 a second time.
            H.S.list_episodes.return_value[1]["hasFile"] = True
            asyncio.run(H._handle_tv_season(104, SERIES, 1, "audio", instance=1))
            H.jelly_close.assert_not_awaited()
    H.S.trigger_season_search.assert_not_awaited()
    assert H.S.trigger_episode_search.await_args_list == [call([41], instance=1), call([43], instance=1)]
    assert H.S.delete_episodefiles.await_args_list == [call(12, [41], instance=1), call(12, [43], instance=1)]
    assert H.jelly_close.await_args_list == [call(101), call(102), call(103), call(104)]


@pytest.mark.parametrize("overlap", [False, True])
def test_failed_search_withdraws_only_new_report(monkeypatch, overlap):
    if overlap:
        H._register_pending_import(12, 1, 1, 101, "Series", instance=1)
    for name in ("trigger_season_search", "trigger_episode_search"):
        monkeypatch.setattr(H.S, name, AsyncMock(side_effect=RuntimeError("unavailable")))
    with pytest.raises(RuntimeError, match="unavailable"):
        asyncio.run(H._handle_tv_season(102, SERIES, 1, "video", instance=1))
    assert not H._PENDING_IMPORT_GROUPS
    store = H.pending_imports("sonarr", 1)
    assert {key: entry["issue_ids"] for key, entry in store.items()} == ({(12, 1, 1): {101}} if overlap else {})

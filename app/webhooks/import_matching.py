"""Identify the server behind an import without trusting a local ID alone."""

import asyncio
from collections import OrderedDict
from time import monotonic

import httpx

from app.services import radarr, sonarr
from app.services.arr_instances import ArrInstance


async def _instance_name(client: httpx.AsyncClient, server: ArrInstance) -> str | None:
    try:
        response = await client.get(f"{server.base}/system/status", headers=server.headers)
        response.raise_for_status()
        name = response.json().get("instanceName")
        return name.strip().casefold() if isinstance(name, str) else None
    except (httpx.HTTPError, ValueError, AttributeError):
        return None


async def match_instance(service: str, payload: dict, instance: int | None, catalogue_id: int | None) -> int | None:
    """Only narrow the candidates with evidence from configured servers."""
    movie = service == "radarr"
    servers = (radarr if movie else sonarr).instances()
    candidates = set(servers)
    if instance is not None:
        candidates.intersection_update({instance})

    # A public application URL may differ from our internal address. Never
    # contact a URL provided by a webhook or send it an API key.
    url = payload.get("applicationUrl")
    if isinstance(url, str) and url.strip():
        base = url.strip().rstrip("/") + "/api/v3"
        matches = {index for index, server in servers.items() if server.base == base}
        if matches:
            candidates &= matches

    name = payload.get("instanceName")
    if candidates and len(servers) > 1 and isinstance(name, str) and name.strip():
        indices = sorted(candidates)
        async with httpx.AsyncClient(timeout=3) as client:
            names = await asyncio.gather(*(_instance_name(client, servers[i]) for i in indices))
        # A missing response cannot establish uniqueness. Keep unknown servers
        # in the running, but never pick one by elimination alone.
        matched = {i for i, value in zip(indices, names) if value == name.strip().casefold()}
        unknown = {i for i, value in zip(indices, names) if not value}
        if not matched and len(unknown) != len(indices):
            return None
        candidates = matched | unknown

    if len(candidates) > 1 and catalogue_id:
        # Include servers with no pending issues. An unrelated import can have
        # exactly the same local ID as the only report we're waiting for.
        lookup = radarr.get_movie_by_tmdb if movie else sonarr.get_series_by_tvdb
        local_id = payload["movie" if movie else "series"]["id"]
        indices = sorted(candidates)
        try:
            rows = await asyncio.wait_for(asyncio.gather(
                *(lookup(catalogue_id, instance=i) for i in indices)
            ), timeout=3)
        except (httpx.HTTPError, asyncio.TimeoutError, ValueError, TypeError, KeyError):
            return None
        field = "tmdbId" if movie else "tvdbId"
        for index, row in zip(indices, rows):
            if row is None:
                candidates.remove(index)
            elif not isinstance(row, dict) or row.get(field) != catalogue_id or type(row.get("id")) is not int:
                return None
            elif row["id"] != local_id:
                candidates.remove(index)

    return next(iter(candidates)) if len(candidates) == 1 else None


# On Import and On Import Complete may describe the same file. One season
# pack can cover many episodes, and a later re-grab can reuse the torrent hash.
_recent = OrderedDict()


def delivery_ids(payload: dict, service: str, instance: int, key) -> list[tuple]:
    files = payload.get("episodeFiles")
    if not isinstance(files, list):
        files = [payload.get("movieFile" if service == "radarr" else "episodeFile")]
    ids = [(service, instance, key, file["id"]) for file in files
           if isinstance(file, dict) and type(file.get("id")) is int and file["id"] > 0]
    if ids:
        return ids
    download = payload.get("downloadId")
    if isinstance(download, str) and download.strip():
        return [(service, instance, key, download.strip().casefold())]
    return []


def remember(deliveries: list[tuple]) -> None:
    for delivery in deliveries:
        _recent[delivery] = monotonic()
        if len(_recent) > 4096:
            _recent.popitem(last=False)


def already_handled(deliveries: list[tuple]) -> bool:
    cutoff = monotonic() - 3600
    return any(_recent.get(token, float("-inf")) > cutoff for token in deliveries)

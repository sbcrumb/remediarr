import os
import re
import asyncio
import logging
from typing import Any, Dict, Optional, Tuple, List

from app.services.jellyseerr import (
    jelly_fetch_issue, jelly_last_human_comment, jelly_comment, jelly_close, is_our_comment
)
from app.services import radarr as R
from app.services import sonarr as S
from app.services import bazarr as B
from app.webhooks import import_matching
from app.services.arr_instances import InstanceNotConfiguredError
from app.services.notify import notify
from app.config import cfg, env_alias

log = logging.getLogger("remediarr")


class AllSeasonsAmbiguousError(ValueError):
    """Issue targets 'All Seasons' and we cannot safely pick one season
    (season_count=0: nothing has files; season_count>1: too destructive)."""
    def __init__(self, season_count: int, title: str):
        self.season_count = season_count
        self.title = title
        if season_count == 0:
            reason = "no seasons have files — nothing to remediate"
        else:
            reason = f"{season_count} seasons have files — too destructive"
        super().__init__(f"All Seasons selected for '{title}' ({reason}).")


def _as_instance_index(val: Any) -> Optional[int]:
    """Parse a Seerr serviceId-shaped value (int, numeric string, or null/bool
    junk) into an instance index, or None if it isn't a usable index."""
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str) and val.strip().isdigit():
        return int(val.strip())
    return None


def _resolve_instance(media: Dict[str, Any]) -> int:
    """Which configured Sonarr/Radarr instance owns this media, per Seerr's
    own multi-instance indexing. Seerr reports this as media.serviceId (or
    serviceId4k for a 4K request) — a 0-based index into however many
    Sonarr/Radarr instances are configured on the Seerr side, in the order
    they were added there. Only used when serviceId/serviceId4k aren't BOTH
    present — see _resolve_instance_for_action for that ambiguous case, which
    is real and confirmed (a title available on both a standard and 4K
    instance reports both fields on the very same issue). Default to instance
    0 when Seerr reports neither, matching pre-v3 single-instance behavior."""
    media = media or {}
    sid = _as_instance_index((media or {}).get("serviceId"))
    if sid is not None:
        return sid
    sid4k = _as_instance_index((media or {}).get("serviceId4k"))
    if sid4k is not None:
        return sid4k
    return 0


# Explicit quality signal a reporter can give in a comment when a title exists
# on both a standard and 4K instance and Seerr's issue data alone can't say
# which one a report concerns (confirmed against real data: the issue payload
# carries nothing 4K-specific at all — see PROJECT.md's v3 notes).
QUALITY_4K_KEYWORDS_ENV = "QUALITY_4K_KEYWORDS"
QUALITY_STANDARD_KEYWORDS_ENV = "QUALITY_STANDARD_KEYWORDS"
_NON_4K = {"non-4k", "non 4k", "non4k", "non-4 k", "non 4 k"}


def _normalise(text: str) -> str:
    text = " ".join(text.casefold().split()).replace("’", "'")
    return re.sub(r"[‐‑–—]", "-", text)


def _quality_hint_from_text(text: str) -> Optional[str]:
    """Scan free text (typically the reporter's own comment) for an explicit
    quality signal. Returns "4k", "standard", or None if the choice is unclear."""
    if not text:
        return None
    standard = {_normalise(word) for word in QUALITY_STANDARD_KEYWORDS if word.strip()}
    ultra = {_normalise(word) for word in QUALITY_4K_KEYWORDS if word.strip()}
    configured = standard | ultra

    # Match the whole phrase first, even if a custom list disables "non-4K".
    # Otherwise the "4K" inside it could select the wrong library.
    words = sorted(configured | _NON_4K, key=len, reverse=True)
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, words)) + r")(?!\w)")
    matches = set(pattern.findall(_normalise(text)))
    if not matches or matches - configured or (matches & standard and matches & ultra):
        return None
    return "standard" if matches & standard else "4k"


def _resolve_instance_for_action(media: Dict[str, Any], reporter_text: str) -> Tuple[Optional[int], bool]:
    """Resolve the instance to actually act on, handling the ambiguous
    both-serviceId-and-serviceId4k case explicitly instead of silently
    guessing. Returns (instance, needs_clarification):
      - needs_clarification=True means we genuinely can't tell which library
        this report is about and instance is meaningless (None) — the caller
        should ask the reporter rather than act.
      - Otherwise instance is the index to use, resolved either from an
        explicit quality keyword in reporter_text or (when unambiguous)
        the normal single-value fallback in _resolve_instance."""
    media = media or {}
    sid = _as_instance_index(media.get("serviceId"))
    sid4k = _as_instance_index(media.get("serviceId4k"))
    if sid is not None and sid4k is not None and sid != sid4k:
        hint = _quality_hint_from_text(reporter_text)
        if hint is None:
            return None, True
        return (sid4k if hint == "4k" else sid), False
    return _resolve_instance(media), False


# env/config
PREFIX = env_alias("SEERR_BOT_COMMENT_PREFIX", "JELLYSEERR_BOT_COMMENT_PREFIX", "[Remediarr]")
CLOSE_ISSUES = env_alias("SEERR_CLOSE_ISSUES", "JELLYSEERR_CLOSE_ISSUES", "true").lower() == "true"
COMMENT_ON_ACTION = env_alias("SEERR_COMMENT_ON_ACTION", "JELLYSEERR_COMMENT_ON_ACTION", "true").lower() == "true"

# Messages - Your requested format
MSG_MOVIE_SUCCESS = os.getenv("MSG_MOVIE_SUCCESS", "{title}: replaced file; new download grabbed. Closing this issue. If anything's still off, comment and I'll take another pass.")
MSG_TV_SUCCESS = os.getenv("MSG_TV_SUCCESS", "{title} S{season:02d}E{episode:02d}: replaced file; new download grabbed. Closing this issue. If anything's still off, comment and I'll take another pass.")
# CONFIRM_REPLACEMENT_IMPORT messages (only used when that flag is on).
MSG_TV_SEARCHING = os.getenv("MSG_TV_SEARCHING", "{title} S{season:02d}E{episode:02d}: deleted the file and started a re-download. I'll comment here once the replacement has imported.")
MSG_TV_IMPORTED = os.getenv("MSG_TV_IMPORTED", "{title} S{season:02d}E{episode:02d}: replacement downloaded and imported. Closing this issue. If anything's still off, comment and I'll take another pass.")
MSG_MOVIE_SEARCHING = os.getenv("MSG_MOVIE_SEARCHING", "{title}: deleted the file and started a re-download. I'll comment here once the replacement has imported.")
MSG_MOVIE_IMPORTED = os.getenv("MSG_MOVIE_IMPORTED", "{title}: replacement downloaded and imported. Closing this issue. If anything's still off, comment and I'll take another pass.")

# Keyword buckets (lower-cased sets)
def _csv(name: str) -> List[str]:
    return [s.strip().lower() for s in os.getenv(name, "").split(",") if s.strip()]

TV_AUDIO = set(_csv("TV_AUDIO_KEYWORDS") or ["no audio", "no sound", "missing audio", "audio issue"])
TV_VIDEO = set(_csv("TV_VIDEO_KEYWORDS") or ["no video", "video glitch", "black screen", "stutter", "pixelation"])
TV_SUBS = set(_csv("TV_SUBTITLE_KEYWORDS") or ["missing subs", "no subtitles", "bad subtitles", "wrong subs", "subs out of sync"])
TV_OTHER = set(_csv("TV_OTHER_KEYWORDS") or ["buffering", "playback error", "corrupt file"])
TV_WRONG = set(_csv("TV_WRONG_KEYWORDS") or ["not the right show", "wrong show", "incorrect show", "wrong episode", "incorrect episode", "not the right episode"])
MOV_AUDIO = set(_csv("MOVIE_AUDIO_KEYWORDS") or ["no audio", "no sound", "audio issue"])
MOV_VIDEO = set(_csv("MOVIE_VIDEO_KEYWORDS") or ["no video", "video missing", "bad video", "broken video", "black screen"])
MOV_SUBS = set(_csv("MOVIE_SUBTITLE_KEYWORDS") or ["missing subs", "no subtitles", "bad subtitles", "wrong subs", "subs out of sync"])
MOV_OTHER = set(_csv("MOVIE_OTHER_KEYWORDS") or ["buffering", "playback error", "corrupt file"])
MOV_WRONG = set(_csv("MOVIE_WRONG_KEYWORDS") or ["not the right movie", "wrong movie", "incorrect movie"])
QUALITY_4K_KEYWORDS = set(_csv(QUALITY_4K_KEYWORDS_ENV) or ["4k", "4 k", "uhd", "2160p"])
QUALITY_STANDARD_KEYWORDS = set(_csv(QUALITY_STANDARD_KEYWORDS_ENV) or (
    _NON_4K | {"1080p", "1080", "standard", "regular", "sd version", "normal quality"}
))

def _bucket_for(text: str, media_type: Optional[str]) -> Optional[str]:
    if not text:
        return None
    t = text.lower()

    # Check for "wrong" first (movie or show/episode) - same reasoning as the
    # TV_SUBS/MOV_SUBS "wrong subs" phrase below: checking wrong before the
    # other buckets keeps "wrong episode" from being caught by some other
    # bucket's substring first.
    if media_type == "movie":
        for keyword in MOV_WRONG:
            if keyword in t:
                return "wrong"
    elif media_type in ("tv", "series"):
        for keyword in TV_WRONG:
            if keyword in t:
                return "wrong"

    # Check other buckets using substring matching
    for keyword in (MOV_AUDIO | TV_AUDIO):
        if keyword in t:
            return "audio"
    
    for keyword in (MOV_VIDEO | TV_VIDEO):
        if keyword in t:
            return "video"
    
    for keyword in (MOV_SUBS | TV_SUBS):
        if keyword in t:
            return "subtitle"
    
    for keyword in (MOV_OTHER | TV_OTHER):
        if keyword in t:
            return "other"

    return None

# Seerr issue TYPE -> bucket, for ISSUE_TYPE_AS_BUCKET mode (no comment needed).
# Ints match the upstream Overseerr/Jellyseerr IssueType enum
# (server/constants/issue.ts: VIDEO=1, AUDIO=2, SUBTITLES=3, OTHER=4). The webhook
# body's string `issue_type` is preferred; this int `issueType` is the fallback.
_ISSUE_TYPE_INT_TO_BUCKET = {1: "video", 2: "audio", 3: "subtitle", 4: "other"}
_VALID_TYPE_BUCKETS = {"audio", "video", "subtitle", "other"}

def _bucket_from_issue_type(issue: Dict[str, Any]) -> Optional[str]:
    """Derive the bucket straight from the Seerr issue TYPE (comment ignored).

    Prefers the webhook-body string ``issue_type`` ("audio"/"video"/...);
    falls back to the API integer ``issueType`` (1=video, 2=audio, 3=subtitle,
    4=other). Returns None if neither yields a valid bucket. "wrong" is not
    reachable here (Seerr has no "wrong" issue type) — that stays keyword-only.
    """
    if not issue:
        return None
    raw = str(issue.get("issue_type") or "").strip().lower()
    if raw in _VALID_TYPE_BUCKETS:
        return raw
    iv = _to_int_or_none(issue.get("issueType"))
    if iv in _ISSUE_TYPE_INT_TO_BUCKET:
        return _ISSUE_TYPE_INT_TO_BUCKET[iv]
    return None

def _to_int_or_none(val) -> Optional[int]:
    try:
        if isinstance(val, bool):
            return None
        if isinstance(val, int):
            return val
        if isinstance(val, float):
            return int(val)
        if isinstance(val, str):
            s = val.strip()
            # Skip template placeholders
            if s.startswith("{{") and s.endswith("}}"):
                return None
            # Skip empty or placeholder values
            if s in ("", "null", "undefined", "None"):
                return None
            # Extract first number found
            m = re.search(r"\d+", s)
            if m:
                num = int(m.group())
                # Sanity check - seasons shouldn't be > 100, episodes shouldn't be > 1000
                if num > 1000:
                    return None
                return num
            return None
    except Exception:
        return None
    return None

def _key_looks_like(name: str, want: str) -> bool:
    n = name.lower()
    if want == "season":
        return ("season" in n) and ("reason" not in n)
    if want == "episode":
        return "episode" in n
    return False

def _maybe_int_from_obj(v: Any) -> Optional[int]:
    if isinstance(v, dict):
        for _, v2 in v.items():
            iv = _to_int_or_none(v2)
            if iv is not None:
                return iv
    return _to_int_or_none(v)

def _walk_for_season_episode(o: Any) -> Tuple[Optional[int], Optional[int]]:
    s_found: Optional[int] = None
    e_found: Optional[int] = None
    def _walk(node: Any):
        nonlocal s_found, e_found
        if node is None or (s_found is not None and e_found is not None):
            return
        if isinstance(node, dict):
            for k, v in node.items():
                # Be more specific about what keys we accept
                if s_found is None and _key_looks_like(k, "season"):
                    sv = _maybe_int_from_obj(v)
                    # Sanity check: seasons should be 1-50
                    if sv is not None and 1 <= sv <= 50:
                        s_found = sv
                if e_found is None and _key_looks_like(k, "episode"):
                    ev = _maybe_int_from_obj(v)
                    # Sanity check: episodes should be 1-999, not series IDs (which are often 100+)
                    if ev is not None and 1 <= ev <= 999:
                        # Additional check: if this looks like a series ID (>100), skip it
                        if ev > 100 and k.lower() in ["id", "seriesid", "series_id"]:
                            continue
                        e_found = ev
                _walk(v)
        elif isinstance(node, list):
            for it in node:
                _walk(it)
    _walk(o)
    return s_found, e_found

def _extract_season_episode_from_text(text: str) -> Tuple[Optional[int], Optional[int]]:
    m = re.search(r"[Ss](\d{1,3})[Ee](\d{1,3})", text or "")
    if m:
        return int(m.group(1)), int(m.group(2))
    sm = re.search(r"Season\s+(\d{1,3})", text or "", re.IGNORECASE)
    em = re.search(r"Episode\s+(\d{1,3})", text or "", re.IGNORECASE)
    return (int(sm.group(1)) if sm else None, int(em.group(1)) if em else None)

# In-memory cooldown to avoid loops
_COOLDOWN: Dict[int, float] = {}
_COOLDOWN_SEC = int(os.getenv("REMEDIARR_ISSUE_COOLDOWN_SEC", "90"))

def _under_cooldown(issue_id: int) -> bool:
    import time
    now = time.time()
    ts = _COOLDOWN.get(issue_id, 0)
    if now < ts:
        rem = int(ts - now)
        log.info("Issue %s under cooldown (%ss remaining) — skipping.", issue_id, rem)
        return True
    return False

def _bump_cooldown(issue_id: int) -> None:
    import time
    _COOLDOWN[issue_id] = time.time() + _COOLDOWN_SEC

# Media-level cooldown — separate from the per-issue one above, which only
# ever recognizes the SAME Seerr issue_id firing again (a comment reply, a
# duplicate webhook delivery). Two different issue_ids reporting the same
# underlying movie/episode (one person filing twice with a different Seerr
# issue type, or two different people hitting the same bad episode) each get
# a fresh issue_id, so the per-issue cooldown never sees them as related and
# each would run its own delete+redownload independently. _PENDING_IMPORTS
# already merges a second confirm-eligible duplicate into the first one's
# in-flight wait (see _register_pending_import), but that merge only exists
# while the first remediation is still pending; a duplicate arriving shortly
# after the first one already resolved would otherwise still start a brand
# new cycle on an episode that was just fixed. Keyed on the media itself
# (not the issue), checked once per handler before any Sonarr/Radarr action.
_MEDIA_COOLDOWN: Dict[Tuple, float] = {}
_MEDIA_COOLDOWN_SEC = int(os.getenv("REMEDIARR_MEDIA_COOLDOWN_SEC", "1800"))

def _under_media_cooldown(key: Tuple) -> bool:
    import time
    now = time.time()
    ts = _MEDIA_COOLDOWN.get(key, 0)
    if now < ts:
        rem = int(ts - now)
        log.info("Media %s under cooldown (%ss remaining) — skipping duplicate remediation.", key, rem)
        return True
    return False

def _bump_media_cooldown(key: Tuple) -> None:
    import time
    _MEDIA_COOLDOWN[key] = time.time() + _MEDIA_COOLDOWN_SEC

_ALL_EPISODES_SENTINELS = {"all episodes", "all", "0", ""}

def _parse_episode_list_from_text(text: str, known_season: Optional[int] = None) -> List[int]:
    """Read episode lists, short ranges and SxxExx references for one season."""
    # "Episodes 1 and 3, 4K" must never add episode 4 to the request.
    text = re.sub(r"\b(?:4\s*k|(?:480|720|1080|2160)p)\b", "quality", text or "", flags=re.I)
    episodes = set()
    for block in re.findall(r"\bep(?:isodes?|s)?\s+([\d,\s–-]+(?:and\s+[\d,\s–-]+)*)", text, re.I):
        for lower, upper in re.findall(r"(\d+)\s*[-–]\s*(\d+)", block):
            start, end = int(lower), int(upper)
            if end < start or end - start > 50:
                raise ValueError("Unclear episode range")
            episodes.update(range(start, end + 1))
        episodes.update(int(number) for number in re.findall(r"\d+", block))

    for season_number, episode_number in re.findall(r"\bS(\d{1,3})E(\d{1,3})\b", text, re.I):
        if known_season is not None and int(season_number) != known_season:
            raise ValueError("Reported episode belongs to a different season")
        episodes.add(int(episode_number))

    if any(number < 1 or number > 1000 for number in episodes):
        raise ValueError("Invalid episode number")
    return sorted(episodes)


def _is_all_episodes(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, (int, float)) and int(value) == 0:
        return True
    if isinstance(value, str) and value.strip().lower() in _ALL_EPISODES_SENTINELS:
        return True
    return False

# CONFIRM_REPLACEMENT_IMPORT: issues awaiting a Sonarr "On Import" webhook before we
# comment success + close. Keyed by (series_id, season, episode) -> {"issue_ids": set,
# "title": str}. One episode can have several open issues (a re-open, or two people
# reporting the same break); all of them close on the single import. In-memory and
# best-effort: cleared on restart (a pending issue simply stays open — fail-safe).
_PENDING_IMPORTS: Dict[Tuple[int, int, int], Dict[str, Any]] = {}
_PENDING_MOVIE_IMPORTS: Dict[int, Dict[str, Any]] = {}
_EXTRA_IMPORTS: dict[tuple[str, int], dict] = {}


def pending_imports(service: str, instance: int) -> dict:
    if instance == 0:
        return _PENDING_MOVIE_IMPORTS if service == "radarr" else _PENDING_IMPORTS
    return _EXTRA_IMPORTS.setdefault((service, instance), {})


def _pending_stores(service: str):
    yield 0, pending_imports(service, 0)
    for (kind, index), store in _EXTRA_IMPORTS.items():
        if kind == service:
            yield index, store


def _withdraw_issue(issue_id: int) -> None:
    """Remove just this report, keeping other reports for the same files."""
    import_matching.cancel_close(issue_id)
    _PENDING_IMPORT_GROUPS.pop(issue_id, None)
    for store in (_PENDING_IMPORTS, _PENDING_MOVIE_IMPORTS, *_EXTRA_IMPORTS.values()):
        for key, entry in list(store.items()):
            entry["issue_ids"].discard(issue_id)
            if not entry["issue_ids"]:
                del store[key]


# Multi-instance 4K ambiguity: issues waiting on the reporter to say which
# library ("4k" or "standard") their report is about, keyed by issue_id ->
# {"bucket": str, "title": str}. Needed because in keyword-scan mode
# (ISSUE_TYPE_AS_BUCKET=false) the reply itself ("4k") won't match any bucket
# keyword on its own — the bucket we already determined when we first asked
# has to be remembered so the reply resumes the original fix instead of
# dead-ending as "no actionable keywords". In-memory/best-effort like
# _PENDING_IMPORTS: cleared on restart, issue simply stays open (fail-safe).
_PENDING_INSTANCE_CLARIFICATION: Dict[int, Dict[str, Any]] = {}

def _register_pending_import(series_id: int, season: int, episode: int,
                             issue_id: int, title: str, instance: int = 0, tvdb_id: int | None = None) -> bool:
    """Arm an issue to be closed when Sonarr imports (series_id, season, episode).

    Returns True if this is the first issue waiting on that episode (the caller
    should delete + re-search), or False if a remediation for the same episode is
    already in flight (the caller should NOT re-delete/re-search the in-progress
    download — just merge this issue_id; all waiting issues close on the import).
    """
    import_matching.cancel_close(issue_id)
    key = (series_id, season, episode)
    store = pending_imports("sonarr", instance)
    existing = store.get(key)
    if existing is None:
        store[key] = {"issue_ids": {issue_id}, "title": title, "catalogue_id": tvdb_id}
        fresh = True
    else:
        existing["issue_ids"].add(issue_id)
        fresh = False
    log.info("Awaiting Sonarr import to confirm issue %s (%s S%02dE%02d) — %s; %d episode(s) pending",
             issue_id, title, season, episode,
             "new remediation" if fresh else "merged into in-flight remediation",
             len(store))
    return fresh

# CONFIRM_REPLACEMENT_IMPORT for a season or multi-episode fix: one issue has to
# wait on SEVERAL episodes importing, not just one, so _register_pending_import's
# one-key-per-issue model doesn't fit — an issue registered under N keys would
# otherwise get N separate "imported" comments and N close attempts as each
# episode's import webhook lands. Keyed by issue_id -> {"remaining": set of
# (series_id, season, episode) still outstanding, "instance": int, "label": str}
# (label is how the final comment refers to the batch, e.g. "Season 02" or
# "S02 (E01, E03)"). handle_sonarr_import only finalizes the issue once
# "remaining" is empty. Same in-memory/best-effort/fail-safe caveat as
# _PENDING_IMPORTS.
_PENDING_IMPORT_GROUPS: Dict[int, Dict[str, Any]] = {}

def _register_pending_import_group(series_id: int, season: int, episodes: List[int],
                                    issue_id: int, title: str, label: str, instance: int = 0,
                                    tvdb_id: int | None = None) -> List[int]:
    """Arm an issue to be closed only once every one of `episodes` has
    imported — the season/multi-episode counterpart to
    _register_pending_import. Each individual episode still shares
    _PENDING_IMPORTS with the single-episode path, so a concurrent
    single-episode issue on the same episode merges normally.

    Returns the episode numbers that are genuinely new remediations (the
    caller should delete + re-search only those); an episode already being
    remediated by another in-flight issue is merged into that work instead
    of being re-deleted.
    """
    import_matching.cancel_close(issue_id)
    fresh: List[int] = []
    remaining: set = set()
    store = pending_imports("sonarr", instance)
    for ep in episodes:
        key = (series_id, season, ep)
        remaining.add(key)
        existing = store.get(key)
        if existing is None:
            store[key] = {"issue_ids": {issue_id}, "title": title, "catalogue_id": tvdb_id}
            fresh.append(ep)
        else:
            existing["issue_ids"].add(issue_id)
    _PENDING_IMPORT_GROUPS[issue_id] = {"remaining": remaining, "instance": instance, "label": label}
    log.info("Awaiting Sonarr import to confirm issue %s (%s %s) — %d/%d episode(s) new remediation, %d episode(s) pending for this issue",
              issue_id, title, label, len(fresh), len(episodes), len(remaining))
    return fresh

def _sonarr_import_keys(payload: Dict[str, Any]) -> List[Tuple[int, int, int]]:
    """Extract (series_id, season, episode) keys from a Sonarr Connect webhook.

    Any "Download" import yields keys — a fresh import OR an upgrade. A new file
    landing for a pending episode is a plausible fix regardless of why; and since
    our remediation deletes first, the normal replacement lands as a fresh import,
    so an upgrade event only ever matches a pending entry whose episode already
    has a file — i.e. it usefully backstops a missed fresh-import webhook. Other
    events (Test, Grab, Rename, health, etc.) yield none so the endpoint no-ops.
    """
    if (payload.get("eventType") or "") != "Download":
        return []
    series = payload.get("series") or {}
    sid = series.get("id") if isinstance(series, dict) else None
    if type(sid) is not int or sid < 1:
        return []
    keys: List[Tuple[int, int, int]] = []
    episodes = payload.get("episodes")
    if not isinstance(episodes, list):
        return []
    for ep in episodes:
        if not isinstance(ep, dict):
            continue
        s = ep.get("seasonNumber")
        e = ep.get("episodeNumber")
        if type(s) is int and type(e) is int:
            keys.append((sid, s, e))
    return keys


def _register_pending_movie_import(movie_id: int, issue_id: int, title: str, instance: int = 0,
                                   tmdb_id: int | None = None) -> bool:
    """Arm an issue to be closed when Radarr imports movie_id.

    Returns True if this is the first issue waiting on that movie (caller should
    delete + re-search), False if a remediation is already in flight (caller should
    skip delete/search and just attach this issue_id to the existing entry).
    """
    import_matching.cancel_close(issue_id)
    store = pending_imports("radarr", instance)
    existing = store.get(movie_id)
    if existing is None:
        store[movie_id] = {"issue_ids": {issue_id}, "title": title, "catalogue_id": tmdb_id}
        fresh = True
    else:
        existing["issue_ids"].add(issue_id)
        fresh = False
    log.info("Awaiting Radarr import to confirm issue %s (%s) — %s; %d movie(s) pending",
             issue_id, title,
             "new remediation" if fresh else "merged into in-flight remediation",
             len(store))
    return fresh

def _radarr_import_movie_id(payload: Dict[str, Any]) -> Optional[int]:
    """Extract the Radarr movie id from a Radarr Connect webhook payload.

    Returns the id on any Download event (fresh import or upgrade); returns None
    for all other event types (Test, Grab, Rename, Health, etc.) so the endpoint
    no-ops cleanly.
    """
    if (payload.get("eventType") or "") != "Download":
        return None
    movie = payload.get("movie") or {}
    mid = movie.get("id") if isinstance(movie, dict) else None
    if type(mid) is not int or mid < 1:
        return None
    return mid


async def _tv_episode_from_payload(payload: Dict[str, Any], instance: int = 0) -> Tuple[int, Dict[str, Any], int, int]:
    """Returns (series_id, series, season, episode) where episode=0 means all episodes in season."""
    issue = payload.get("issue") or {}
    media = payload.get("media") or {}
    comment = payload.get("comment") or {}

    tvdb_id = media.get("tvdbId") or media.get("tvdbid")
    if not tvdb_id:
        raise ValueError("Missing tvdbId")

    # Try explicit keys first - handle both string and int values
    season_candidates = [
        issue.get("problemSeason"),  # This is the correct field name!
        issue.get("affected_season"),
        issue.get("affectedSeason"),
        media.get("seasonNumber"),
        media.get("season")
    ]
    episode_candidates = [
        issue.get("problemEpisode"),  # This is the correct field name!
        issue.get("affected_episode"),
        issue.get("affectedEpisode"),
        media.get("episodeNumber"),
        media.get("episode")
    ]

    season = None
    episode = None
    all_episodes_in_season = False

    # Check if episode field explicitly signals "all episodes"
    raw_episode = issue.get("problemEpisode") or issue.get("affected_episode") or issue.get("affectedEpisode")
    if _is_all_episodes(raw_episode):
        all_episodes_in_season = True

    # Extract season
    for candidate in season_candidates:
        if candidate is not None:
            # Handle string values that might be numbers
            if isinstance(candidate, str):
                candidate = candidate.strip()
                if candidate and not candidate.startswith("{{"):
                    try:
                        season = int(candidate)
                        break
                    except ValueError:
                        continue
            elif isinstance(candidate, (int, float)):
                season = int(candidate)
                break

    # Extract episode (skip if already flagged as all-episodes)
    if not all_episodes_in_season:
        for candidate in episode_candidates:
            if candidate is not None:
                if isinstance(candidate, str):
                    candidate = candidate.strip()
                    if candidate and not candidate.startswith("{{"):
                        try:
                            episode = int(candidate)
                            break
                        except ValueError:
                            continue
                elif isinstance(candidate, (int, float)):
                    episode = int(candidate)
                    break

    log.info("After explicit extraction: season=%s, episode=%s, all_episodes=%s", season, episode, all_episodes_in_season)

    if not all_episodes_in_season:
        # If we got both from explicit extraction, skip fallbacks
        if season is not None and episode is not None:
            log.info("Found season/episode from explicit extraction: S%02dE%02d", season, episode)
        else:
            # Fallback: parse from text
            if season is None or episode is None:
                text = " ".join([
                    str(payload.get("subject") or ""),
                    str(issue.get("issue_type") or ""),
                    str(issue.get("issue_status") or ""),
                    str(payload.get("message") or ""),
                    str(comment.get("comment_message") or ""),
                    str(comment.get("message") or "")
                ])
                s2, e2 = _extract_season_episode_from_text(text)
                season = season if season is not None else s2
                episode = episode if episode is not None else e2
                if s2 or e2:
                    log.info("After text parsing: season=%s, episode=%s", season, episode)

            # Fallback: walk the entire payload for season/episode
            if season is None or episode is None:
                s3, e3 = _walk_for_season_episode(payload)
                season = season if season is not None else s3
                episode = episode if episode is not None else e3
                if s3 or e3:
                    log.info("After payload walk: season=%s, episode=%s", season, episode)

    # Get series from Sonarr
    series = await S.get_series_by_tvdb(int(tvdb_id), instance=instance)
    if not series:
        raise ValueError("Series not found in Sonarr")

    # --- "All Seasons" sentinel (problemSeason=0) ---
    # The reporter sends season=0 both when the user picks "All Seasons" AND
    # when they report a specific episode within season 0 ("Specials") — the
    # payload alone can't tell these apart. Only treat it as the "All Seasons"
    # sentinel when there's no specific episode number attached; a real
    # Specials episode report (season=0, episode=<N>) falls through untouched
    # and is handled like any other specific-episode report.
    if season == 0 and (all_episodes_in_season or episode is None):
        title = series.get("title") or f"Series {series['id']}"
        # That could mean deleting every episode file on disk — too destructive
        # to do blindly. Instead, look at how many seasons actually have files:
        #   1 season  → auto-target that one
        #   >1 season → refuse and leave a comment explaining why
        #   0 seasons → nothing to fix, comment + close
        seasons_with_files = await S.get_seasons_with_files(series["id"], instance=instance)
        if len(seasons_with_files) == 1:
            season = next(iter(seasons_with_files))
            log.info(
                "All Seasons selected for '%s' but only season %s has files — auto-targeting",
                title, season,
            )
        else:
            raise AllSeasonsAmbiguousError(len(seasons_with_files), title)

    if season is None:
        raise ValueError("Missing season number after all extraction attempts")

    # Sanity check season. 0 is allowed through here: it can only still be 0
    # at this point if it's a genuine Specials report that skipped the
    # "All Seasons" sentinel block above (that block always either
    # reassigns season to a real number or raises before reaching here).
    if season < 0 or season > 50:
        raise ValueError(f"Invalid season number: {season}")

    # All-episodes path: return episode=0 as sentinel
    if all_episodes_in_season or episode is None:
        log.info("All-episodes mode for series %s season %s", series["id"], season)
        return series["id"], series, int(season), 0

    if episode < 1 or episode > 1000:
        raise ValueError(f"Invalid episode number: {episode}")

    return series["id"], series, int(season), int(episode)

def _is_bazarr_enabled() -> bool:
    """Check if Bazarr is configured and enabled."""
    return bool(cfg.BAZARR_URL and cfg.BAZARR_API_KEY)

async def _handle_subtitle_with_bazarr(issue_id: int, media_type: str, media_id: int, title: str, 
                                      season: Optional[int] = None, episode: Optional[int] = None) -> bool:
    """Handle subtitle issues using Bazarr. Returns True if handled successfully."""
    if not _is_bazarr_enabled():
        return False
    
    try:
        if media_type == "movie":
            # Get Radarr movie ID and find corresponding Bazarr movie
            bazarr_movie = await B.get_movie_by_radarr_id(media_id)
            if not bazarr_movie:
                log.warning("Movie %s not found in Bazarr", media_id)
                return False
            
            bazarr_id = bazarr_movie.get("id")
            if not bazarr_id:
                log.warning("Bazarr movie missing ID: %s", bazarr_movie)
                return False
            
            # Delete existing subtitles and trigger new search
            deleted = await B.delete_movie_subtitles(bazarr_id)
            log.info("Deleted %s subtitle files for movie %s", deleted, bazarr_id)
            
            success = await B.search_movie_subtitles(bazarr_id)
            if success:
                msg = f"{title}: searched for new subtitles using Bazarr"
                if COMMENT_ON_ACTION:
                    await jelly_comment(issue_id, f"{PREFIX} {msg}")
                await notify(f"Remediarr - Movie Subtitles", msg)
                return True
                
        elif media_type == "tv":
            # Get Sonarr series ID and find corresponding Bazarr series
            bazarr_series = await B.get_series_by_tvdb(media_id)  # Note: this needs TVDB ID, not Sonarr ID
            if not bazarr_series:
                log.warning("Series %s not found in Bazarr", media_id)
                return False
            
            # For TV, we need to find the specific episode in Bazarr
            # This is more complex as we need to match season/episode
            # For now, trigger a general subtitle search for the series
            success = await B.trigger_wanted_search("series")
            if success:
                msg = f"{title} S{season:02d}E{episode:02d}: searched for new subtitles using Bazarr"
                if COMMENT_ON_ACTION:
                    await jelly_comment(issue_id, f"{PREFIX} {msg}")
                await notify(f"Remediarr - TV Subtitles", msg)
                return True
                
    except Exception as e:
        log.error("Bazarr subtitle handling failed: %s", e)
        return False
    
    return False


async def _blocklist_movie(movie_id: int, instance: int = 0) -> None:
    """Blocklist the release behind the current file so the re-search can't grab it again."""
    if not cfg.BLOCKLIST_ON_REPLACE:
        return
    try:
        blocked = await R.blocklist_current_release(movie_id, instance=instance)
        log.info("Blocklisted %s release(s) for movie %s", blocked, movie_id)
    except Exception as e:
        # Never let a blocklist failure block the delete + re-search.
        log.warning("Blocklist failed for movie %s: %s", movie_id, e)


async def _blocklist_episodes(series_id: int, episode_ids: List[int], instance: int = 0) -> None:
    """Blocklist the release(s) behind the current files so the re-search can't grab them again."""
    if not cfg.BLOCKLIST_ON_REPLACE or not episode_ids:
        return
    try:
        blocked = await S.blocklist_current_releases(series_id, episode_ids, instance=instance)
        log.info("Blocklisted %s release(s) for series %s episodes %s", blocked, series_id, episode_ids)
    except Exception as e:
        log.warning("Blocklist failed for series %s episodes %s: %s", series_id, episode_ids, e)


async def _handle_movie(issue_id: int, movie: Dict[str, Any], bucket: str, instance: int = 0) -> None:
    movie_id = movie["id"]
    title = movie.get("title") or f"Movie {movie_id}"

    # "Other" covers everything that isn't a clean video/audio/subtitle defect —
    # including content-mismatch complaints Seerr has no dedicated type for. A
    # blind delete+redownload can't fix those, and closing on search-trigger
    # alone (the old behavior) claimed "fixed" without verifying anything. Take
    # no action at all; leave it for a human.
    if bucket == "other":
        msg = (f"{title}: reported as \"Other\" — this needs a human to take a look. "
               f"I'm not making any automatic changes. Please check manually and close "
               f"this once it's resolved.")
        if COMMENT_ON_ACTION:
            await jelly_comment(issue_id, f"{PREFIX} {msg}")
        await notify("Remediarr - Movie", f"{title}: needs manual review (Other)")
        return

    # Handle subtitle issues with Bazarr if enabled and configured
    if bucket == "subtitle":
        bazarr_handled = await _handle_subtitle_with_bazarr(issue_id, "movie", movie_id, title)
        if bazarr_handled:
            # Close issue if Bazarr handled it successfully
            if CLOSE_ISSUES:
                closed = await jelly_close(issue_id)
                log.info("Issue %s close attempt: %s", issue_id, "success" if closed else "failed")
            return

        # Fall back to traditional approach if Bazarr not available or failed
        log.info("Falling back to traditional subtitle handling for movie %s", movie_id)

    # Confirm-import mode applies only to replace buckets (audio/video/subtitle/wrong).
    # Bazarr-handled subtitle fixes always close at action time.
    confirm = cfg.CONFIRM_REPLACEMENT_IMPORT and bucket in ("audio", "video", "subtitle", "wrong")
    already_pending = confirm and movie_id in pending_imports("radarr", instance)
    media_key = ("movie", instance, movie_id)

    # Delete + re-search unless a remediation for this movie is already in flight,
    # or one already ran and resolved recently (the media-level cooldown below) —
    # a second issue_id for the same movie, reported after the first already
    # finished, would otherwise start a brand new cycle on a movie just fixed
    # minutes ago.
    if not already_pending:
        if _under_media_cooldown(media_key):
            msg = (f"{title}: already remediated recently from another report on this movie — "
                   f"not repeating the fix. If it's still broken, comment again and I'll take another pass.")
            if COMMENT_ON_ACTION:
                await jelly_comment(issue_id, f"{PREFIX} {msg}")
            return

        if bucket in ("audio", "video", "subtitle", "wrong"):
            await _blocklist_movie(movie_id, instance=instance)
            log.info("Deleting movie files for movie %s", movie_id)
            removed = await R.delete_moviefiles(movie_id, instance=instance)
            log.info("Deleted %s movie files", removed)
        log.info("Triggering search for movie %s", movie_id)
        await R.trigger_search_movie(movie_id, instance=instance)
        _bump_media_cooldown(media_key)

    # Confirm-import mode: register the issue as pending and post an interim comment.
    # The Radarr "On Import" webhook (handle_radarr_import) finalizes it once the
    # replacement is actually on disk.
    if confirm:
        _register_pending_movie_import(movie_id, issue_id, title, instance, movie.get("tmdbId"))
        if COMMENT_ON_ACTION:
            msg = MSG_MOVIE_SEARCHING.format(title=title)
            await jelly_comment(issue_id, f"{PREFIX} {msg}")
        await notify("Remediarr - Movie", f"{title}: re-download started; awaiting import")
        return

    # Default: comment success + close at search time.
    msg = MSG_MOVIE_SUCCESS.format(title=title)
    if COMMENT_ON_ACTION:
        await jelly_comment(issue_id, f"{PREFIX} {msg}")
    if CLOSE_ISSUES:
        closed = await jelly_close(issue_id)
        log.info("Issue %s close attempt: %s", issue_id, "success" if closed else "failed")

    await notify("Remediarr - Movie", f"{title}: fixed")

async def _handle_tv_specific_episodes(issue_id: int, series: Dict[str, Any], season: int, episodes: List[int], bucket: str, instance: int = 0) -> None:
    series_id = series["id"]
    title = series.get("title") or f"Series {series_id}"

    # "Other" covers everything that isn't a clean video/audio/subtitle defect —
    # including content-mismatch complaints Seerr has no dedicated type for. A
    # blind delete+redownload can't fix those, and closing on search-trigger
    # alone (the old behavior) claimed "fixed" without verifying anything. Take
    # no action at all; leave it for a human.
    if bucket == "other":
        ep_list = ", ".join(f"E{e:02d}" for e in episodes)
        msg = (f"{title} S{season:02d} ({ep_list}): reported as \"Other\" — this needs "
               f"a human to take a look. I'm not making any automatic changes. Please "
               f"check manually and close this once it's resolved.")
        if COMMENT_ON_ACTION:
            await jelly_comment(issue_id, f"{PREFIX} {msg}")
        await notify(f"Remediarr - TV", f"{title} S{season:02d} ({ep_list}): needs manual review (Other)")
        return

    confirm = cfg.CONFIRM_REPLACEMENT_IMPORT and bucket in ("audio", "video", "subtitle", "wrong")
    store = pending_imports("sonarr", instance) if confirm else {}
    handled_eps: Dict[int, List[int]] = {}
    on_cooldown = 0
    for ep_num in episodes:
        if (series_id, season, ep_num) in store:
            handled_eps[ep_num] = []
            continue
        if confirm and _under_media_cooldown(("tv", instance, series_id, season, ep_num)):
            on_cooldown += 1
            continue
        ep_ids = await S.episode_ids_for(series_id, season, ep_num, instance=instance)
        if not ep_ids:
            log.info("No episode file in Sonarr for S%02dE%02d, skipping", season, ep_num)
            continue
        handled_eps[ep_num] = ep_ids

    if episodes and on_cooldown == len(episodes):
        if COMMENT_ON_ACTION:
            msg = (f"{title} S{season:02d}: I recently started a replacement search for these episodes. "
                   "If they're still broken, comment again after the cooldown ends.")
            await jelly_comment(issue_id, f"{PREFIX} {msg}")
        return

    if not handled_eps:
        log.info("No matching episode files found in Sonarr for S%02d eps %s", season, episodes)
        return

    ep_list = ", ".join(f"E{e:02d}" for e in handled_eps)
    label = f"S{season:02d} ({ep_list})"

    fresh = list(handled_eps)
    if confirm:
        fresh = _register_pending_import_group(
            series_id, season, fresh, issue_id, title, label, instance, tvdb_id=series.get("tvdbId")
        )
    all_episode_ids = [eid for ep in fresh for eid in handled_eps[ep]]
    try:
        if fresh and bucket in ("audio", "video", "subtitle", "wrong"):
            # Episodes from the same season pack share a downloadId. Blocklist once.
            await _blocklist_episodes(series_id, all_episode_ids, instance=instance)
            for ep_num in fresh:
                try:
                    removed = await S.delete_episodefiles(series_id, handled_eps[ep_num], instance=instance)
                    log.info("Deleted %s files for S%02dE%02d", removed, season, ep_num)
                except Exception as e:
                    log.warning("Failed to delete files for S%02dE%02d: %s", season, ep_num, e)
        if all_episode_ids:
            await S.trigger_episode_search(all_episode_ids, instance=instance)
    except (Exception, asyncio.CancelledError):
        if confirm:
            _withdraw_issue(issue_id)
        raise

    # Confirm-import mode: don't claim success/close yet. The Sonarr "On
    # Import" webhook (handle_sonarr_import) finalizes it once every
    # episode above has actually imported.
    if confirm:
        for ep in fresh:
            _bump_media_cooldown(("tv", instance, series_id, season, ep))
        if COMMENT_ON_ACTION:
            msg = f"{title} {label}: re-download in progress. I'll comment here once the replacements have imported."
            await jelly_comment(issue_id, f"{PREFIX} {msg}")
        if fresh:
            await notify("Remediarr - TV", f"{title} {label}: re-download started; awaiting import")
        return

    msg = f"{title} {label}: replaced files; new downloads grabbed. Closing this issue. If anything's still off, comment and I'll take another pass."
    if COMMENT_ON_ACTION:
        await jelly_comment(issue_id, f"{PREFIX} {msg}")
    if CLOSE_ISSUES:
        closed = await jelly_close(issue_id)
        log.info("Issue %s close attempt: %s", issue_id, "success" if closed else "failed")
    await notify(f"Remediarr - TV", f"{title} {label}: fixed")


async def _handle_tv_season(issue_id: int, series: Dict[str, Any], season: int, bucket: str, instance: int = 0) -> None:
    series_id = series["id"]
    title = series.get("title") or f"Series {series_id}"

    # "Other" covers everything that isn't a clean video/audio/subtitle defect —
    # including content-mismatch complaints Seerr has no dedicated type for. A
    # blind delete+redownload can't fix those, and closing on search-trigger
    # alone (the old behavior) claimed "fixed" without verifying anything. Take
    # no action at all; leave it for a human.
    if bucket == "other":
        msg = (f"{title} Season {season:02d}: reported as \"Other\" — this needs a human "
               f"to take a look. I'm not making any automatic changes. Please check "
               f"manually and close this once it's resolved.")
        if COMMENT_ON_ACTION:
            await jelly_comment(issue_id, f"{PREFIX} {msg}")
        await notify(f"Remediarr - TV Season", f"{title} Season {season:02d}: needs manual review (Other)")
        return

    if bucket == "subtitle":
        tvdb_id = series.get("tvdbId")
        if tvdb_id and _is_bazarr_enabled():
            bazarr_handled = await _handle_subtitle_with_bazarr(issue_id, "tv", tvdb_id, title, season, None)
            if bazarr_handled:
                if CLOSE_ISSUES:
                    closed = await jelly_close(issue_id)
                    log.info("Issue %s close attempt: %s", issue_id, "success" if closed else "failed")
                return
        log.info("Falling back to traditional subtitle handling for series %s season %s", series_id, season)

    label = f"Season {season:02d}"

    # Confirm-import mode applies only to the replace buckets (audio/video/
    # subtitle/wrong) — see _handle_tv's identical comment for why. The
    # episode numbers to wait on have to be read BEFORE deleting anything —
    # hasFile flips false the moment a file's gone.
    confirm = cfg.CONFIRM_REPLACEMENT_IMPORT and bucket in ("audio", "video", "subtitle", "wrong")
    if confirm:
        episode_nums = await S.get_episode_numbers_with_files_for_season(series_id, season, instance=instance)
        # Deleted files disappear from Sonarr's hasFile list while a replacement is in flight.
        pending = {ep for sid, sn, ep in pending_imports("sonarr", instance) if (sid, sn) == (series_id, season)}
        if pending or any(_under_media_cooldown(("tv", instance, series_id, season, ep)) for ep in episode_nums):
            await _handle_tv_specific_episodes(issue_id, series, season, sorted(pending.union(episode_nums)), bucket, instance)
            return
        if episode_nums:
            _register_pending_import_group(
                series_id, season, episode_nums, issue_id, title, label, instance, tvdb_id=series.get("tvdbId")
            )
        else:
            log.info("No episode files in Sonarr for series %s season %s; nothing to confirm-wait on", series_id, season)
            confirm = False

    try:
        if bucket in ("audio", "video", "subtitle", "wrong"):
            all_ids = await S.get_all_episode_ids_for_season(series_id, season, instance=instance)
            await _blocklist_episodes(series_id, all_ids, instance=instance)
            removed = await S.delete_all_episodefiles_for_season(series_id, season, instance=instance)
            log.info("Deleted %s episode files for series %s season %s", removed, series_id, season)
        await S.trigger_season_search(series_id, season, instance=instance)
    except (Exception, asyncio.CancelledError):
        if confirm:
            _withdraw_issue(issue_id)
        raise
    log.info("Triggered SeasonSearch for series %s season %s", series_id, season)

    # Confirm-import mode: don't claim success/close yet. The Sonarr "On
    # Import" webhook (handle_sonarr_import) finalizes it once every episode
    # registered above has actually imported.
    if confirm:
        for ep in episode_nums:
            _bump_media_cooldown(("tv", instance, series_id, season, ep))
        if COMMENT_ON_ACTION:
            msg = f"{title} {label}: deleted the files and started a re-download. I'll comment here once the replacements have imported."
            await jelly_comment(issue_id, f"{PREFIX} {msg}")
        await notify(f"Remediarr - TV Season", f"{title} {label}: re-download started; awaiting import")
        return

    msg = f"{title} {label}: replaced files; new downloads grabbed. Closing this issue. If anything's still off, comment and I'll take another pass."
    if COMMENT_ON_ACTION:
        await jelly_comment(issue_id, f"{PREFIX} {msg}")
    if CLOSE_ISSUES:
        closed = await jelly_close(issue_id)
        log.info("Issue %s close attempt: %s", issue_id, "success" if closed else "failed")

    await notify(f"Remediarr - TV Season", f"{title} {label}: fixed")


async def _handle_tv(issue_id: int, series: Dict[str, Any], season: int, episode: int, episode_ids: List[int], bucket: str, instance: int = 0) -> None:
    series_id = series["id"]
    title = series.get("title") or f"Series {series_id}"

    # "Other" covers everything that isn't a clean video/audio/subtitle defect —
    # including content-mismatch complaints Seerr has no dedicated type for. A
    # blind delete+redownload can't fix those, and closing on search-trigger
    # alone (the old behavior) claimed "fixed" without verifying anything. Take
    # no action at all; leave it for a human.
    if bucket == "other":
        msg = (f"{title} S{season:02d}E{episode:02d}: reported as \"Other\" — this needs "
               f"a human to take a look. I'm not making any automatic changes. Please "
               f"check manually and close this once it's resolved.")
        if COMMENT_ON_ACTION:
            await jelly_comment(issue_id, f"{PREFIX} {msg}")
        await notify(f"Remediarr - TV", f"{title} S{season:02d}E{episode:02d}: needs manual review (Other)")
        return

    # Handle subtitle issues with Bazarr if enabled and configured
    if bucket == "subtitle":
        # For TV shows, we need the TVDB ID to find the series in Bazarr
        tvdb_id = series.get("tvdbId")
        if tvdb_id:
            bazarr_handled = await _handle_subtitle_with_bazarr(issue_id, "tv", tvdb_id, title, season, episode)
            if bazarr_handled:
                # Close issue if Bazarr handled it successfully
                if CLOSE_ISSUES:
                    closed = await jelly_close(issue_id)
                    log.info("Issue %s close attempt: %s", issue_id, "success" if closed else "failed")
                return

        # Fall back to traditional approach if Bazarr not available or failed
        log.info("Falling back to traditional subtitle handling for series %s", series_id)

    # Confirm-import mode applies only to the replace buckets (audio/video/subtitle).
    # NB Bazarr-handled subtitle fixes return early above and always close at action
    # time (a Bazarr search produces no Sonarr import to wait for).
    confirm = cfg.CONFIRM_REPLACEMENT_IMPORT and bucket in ("audio", "video", "subtitle", "wrong")
    already_pending = confirm and (series_id, season, episode) in pending_imports("sonarr", instance)
    media_key = ("tv", instance, series_id, season, episode)

    # Delete + re-search — unless a remediation for this exact episode is already in
    # flight (same download in progress; re-deleting it would be wasteful, so we
    # just attach this issue to the existing pending entry below), or one already
    # ran and resolved recently (the media-level cooldown below) — a second
    # issue_id for the same episode, reported after the first already finished,
    # would otherwise start a brand new cycle on an episode just fixed minutes ago.
    if not already_pending:
        if _under_media_cooldown(media_key):
            msg = (f"{title} S{season:02d}E{episode:02d}: already remediated recently from "
                   f"another report on this episode — not repeating the fix. If it's still "
                   f"broken, comment again and I'll take another pass.")
            if COMMENT_ON_ACTION:
                await jelly_comment(issue_id, f"{PREFIX} {msg}")
            return

        removed = 0
        if bucket in ("audio", "video", "subtitle", "wrong"):
            await _blocklist_episodes(series_id, episode_ids, instance=instance)
            log.info("Deleting episode files for series %s, episodes %s", series_id, episode_ids)
            removed = await S.delete_episodefiles(series_id, episode_ids, instance=instance)
            log.info("Deleted %s episode files", removed)
        log.info("Triggering search for series %s episodes %s", series_id, episode_ids)
        await S.trigger_episode_search(episode_ids, instance=instance)
        _bump_media_cooldown(media_key)

    # Confirm-import mode: don't claim success/close yet. Register the issue as
    # pending and post an interim comment; the Sonarr "On Import" webhook
    # (handle_sonarr_import) finalizes it once the replacement is actually on disk.
    if confirm:
        _register_pending_import(series_id, season, episode, issue_id, title, instance, series.get("tvdbId"))
        if COMMENT_ON_ACTION:
            msg = MSG_TV_SEARCHING.format(title=title, season=season, episode=episode)
            await jelly_comment(issue_id, f"{PREFIX} {msg}")
        await notify(f"Remediarr - TV", f"{title} S{season:02d}E{episode:02d}: re-download started; awaiting import")
        return

    # Default: comment success + close at search time.
    msg = MSG_TV_SUCCESS.format(title=title, season=season, episode=episode)
    if COMMENT_ON_ACTION:
        await jelly_comment(issue_id, f"{PREFIX} {msg}")
    if CLOSE_ISSUES:
        closed = await jelly_close(issue_id)
        log.info("Issue %s close attempt: %s", issue_id, "success" if closed else "failed")

    await notify(f"Remediarr - TV", f"{title} S{season:02d}E{episode:02d}: fixed")

async def handle_sonarr_import(payload: Dict[str, Any], instance: Optional[int] = None) -> Dict[str, Any]:
    keys = _sonarr_import_keys(payload)
    return await _confirm_import("sonarr", instance, payload, keys)


async def handle_radarr_import(payload: Dict[str, Any], instance: Optional[int] = None) -> Dict[str, Any]:
    movie_id = _radarr_import_movie_id(payload)
    return await _confirm_import("radarr", instance, payload, [movie_id] if movie_id else [])


async def _close_imported_issue(issue_id: int) -> bool:
    try:
        return await jelly_close(issue_id)
    except Exception as exc:
        log.warning("Could not close issue %s after import: %s", issue_id, exc)
        return False


async def _confirm_import(service: str, instance: int | None, payload: dict, keys: list) -> dict:
    if not keys:
        return {"ok": True, "detail": "ignored: not an import event"}

    movie = service == "radarr"
    catalogue_id = payload["movie"].get("tmdbId") if movie else payload["series"].get("tvdbId")
    if catalogue_id is not None and (type(catalogue_id) is not int or catalogue_id < 1):
        return {"ok": True, "detail": "ignored: invalid catalogue ID"}

    # Most imports have nothing to do with an issue. Avoid network calls for them.
    ignored = {"ok": True, "detail": "ignored: no pending issue for this import"}
    retries = import_matching.close_retries(service, payload, keys, catalogue_id) if CLOSE_ISSUES else {}
    if not retries and all(store.keys().isdisjoint(keys) for _, store in _pending_stores(service)):
        return ignored
    index = await import_matching.match_instance(service, payload, instance, catalogue_id)
    if index is None:
        log.warning("Cannot identify %s sender. Check /webhook/%s/<instance> on each server.", service, service)
        return {"ok": True, "detail": "ignored: ambiguous or conflicting sender"}

    store = pending_imports(service, index)
    handled = 0
    for issue_id, original in retries.get(index, {}).items():
        # A busy server can evict the delivery before the close retry expires.
        if not import_matching.already_handled(original):
            import_matching.remember(original)
        if await _close_imported_issue(issue_id):
            import_matching.cancel_close(issue_id)
            handled += 1

    for key in dict.fromkeys(keys):
        entry = store.get(key)
        if not entry:
            continue
        if catalogue_id and entry.get("catalogue_id") and entry["catalogue_id"] != catalogue_id:
            log.warning("Ignoring %s[%s] import for %s with a different catalogue ID", service, index, key)
            continue
        deliveries = import_matching.delivery_ids(payload, service, index, key)
        if import_matching.already_handled(deliveries) and set(deliveries).isdisjoint(entry.get("retry_comment", ())):
            continue
        pending = store.pop(key)
        title = pending["title"]
        failed = set()
        for issue_id in sorted(pending["issue_ids"]):
            group = _PENDING_IMPORT_GROUPS.get(issue_id)
            if group:
                if group["instance"] != index:
                    failed.add(issue_id)
                    continue
                group["remaining"].discard(key)
                if group["remaining"]:
                    continue

            try:
                if COMMENT_ON_ACTION:
                    if group:
                        msg = (f"{title} {group['label']}: replacement(s) downloaded and imported. "
                               "Closing this issue. If anything's still off, comment and I'll take another pass.")
                    elif movie:
                        msg = MSG_MOVIE_IMPORTED.format(title=title)
                    else:
                        msg = MSG_TV_IMPORTED.format(title=title, season=key[1], episode=key[2])
                    await jelly_comment(issue_id, f"{PREFIX} {msg}")
            except Exception as exc:
                log.warning("Could not finalise issue %s on %s[%s]: %s", issue_id, service, index, exc)
                failed.add(issue_id)
                continue

            _PENDING_IMPORT_GROUPS.pop(issue_id, None)
            if CLOSE_ISSUES and not await _close_imported_issue(issue_id):
                import_matching.defer_close(issue_id, deliveries, catalogue_id or pending.get("catalogue_id"))

        if failed:
            # A sibling issue may have a close retry for this same delivery.
            store[key] = {**pending, "issue_ids": failed, "retry_comment": deliveries}
        else:
            import_matching.remember(deliveries)
        if len(failed) < len(pending["issue_ids"]):
            label = title if movie else f"{title} S{key[1]:02d}E{key[2]:02d}"
            await notify("Remediarr - Movie" if movie else "Remediarr - TV", f"{label}: replacement imported")
            handled += 1

    return {"ok": True, "detail": f"import handled: {handled}"} if handled else ignored


async def handle_jellyseerr(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Main webhook entry. We always fetch the issue to normalize fields."""
    # Issue id (from payload or fail)
    raw_issue = (payload.get("issue") or {})
    issue_id = raw_issue.get("issue_id") or payload.get("issue_id")
    try:
        issue_id = int(issue_id)
    except Exception:
        issue_id = None

    if not issue_id:
        log.info("Webhook missing issue_id; ignoring. Payload keys: %s", list(payload.keys()))
        return {"ok": True, "detail": "ignored: no issue_id"}

    log.info("Processing issue %s", issue_id)

    notice = str(payload.get("notification_type", "")).strip().upper()
    event = str(payload.get("event", "")).strip().lower()
    reopened = notice == "ISSUE_REOPENED" or event.endswith("issue reopened")
    if reopened:
        import_matching.cancel_close(issue_id)
    if (notice == "ISSUE_RESOLVED" or event.endswith("issue resolved")
            or str(raw_issue.get("issue_status", "")).upper() in ("RESOLVED", "2")):
        _withdraw_issue(issue_id)
        _PENDING_INSTANCE_CLARIFICATION.pop(issue_id, None)
        _COOLDOWN.pop(issue_id, None)
        log.info("Issue %s already resolved, skipping", issue_id)
        return {"ok": True, "detail": "ignored: issue already resolved"}

    # Fetch the full issue details and merge with payload
    issue = await jelly_fetch_issue(issue_id)
    
    # Create enriched payload with both original payload and fetched issue data
    enriched_payload = {
        **payload,
        "issue": {**(payload.get("issue") or {}), **issue},
        "media": {**(payload.get("media") or {}), **(issue.get("media") or {})},
    }
    
    # Extract canonical context from enriched data
    media = enriched_payload.get("media") or {}
    media_type = (media.get("mediaType") or media.get("type") or "").lower()
    tmdb = media.get("tmdbId")
    tvdb = media.get("tvdbId")

    log.info("Issue context: media_type=%s, tmdb=%s, tvdb=%s", media_type, tmdb, tvdb)

    # Last human comment & bucket
    last = await jelly_last_human_comment(issue_id)
    log.info("Jellyseerr: last human comment on issue %s: %r", issue_id, last)
    
    instance, needs_clarification = _resolve_instance_for_action(media, last)
    if cfg.CONFIRM_REPLACEMENT_IMPORT:
        service = "radarr" if media_type == "movie" else "sonarr"
        for index, store in _pending_stores(service):
            if any(issue_id in entry["issue_ids"] for entry in store.values()):
                if index == instance:
                    return {"ok": True, "detail": "ignored: already awaiting import"}
                if not reopened:
                    return {"ok": True, "detail": "ignored: awaiting import on another instance"}
                _withdraw_issue(issue_id)
                break

    if reopened:
        _COOLDOWN.pop(issue_id, None)
        _PENDING_INSTANCE_CLARIFICATION.pop(issue_id, None)

    # Skip if our own comment (prevent loops)
    if is_our_comment(last):
        log.info("Last comment is ours; skipping.")
        return {"ok": True, "detail": "ignored: our comment"}
    
    # Skip if this comment was already processed (prevent comment-triggered loops)
    comment_msg = (payload.get("comment") or {}).get("comment_message", "")
    if is_our_comment(comment_msg):
        log.info("Current comment is ours; skipping.")
        return {"ok": True, "detail": "ignored: processing our own comment"}

    # Bucket: ISSUE_TYPE_AS_BUCKET => the Seerr issue TYPE drives the action and
    # the comment is ignored; otherwise use the comment keyword scan (default).
    if cfg.ISSUE_TYPE_AS_BUCKET:
        bucket = _bucket_from_issue_type(enriched_payload.get("issue") or {})
        log.info("Issue-type mode: issue_type -> bucket=%s", bucket)
    else:
        bucket = _bucket_for(last, media_type)
        log.info("Keyword scan: %r -> bucket=%s", last, bucket)

    # A reply that's only a quality clarification ("4k"/"standard") won't match
    # any bucket keyword on its own in keyword-scan mode — reuse the bucket we
    # remembered from when we originally asked, so the reply resumes the fix
    # instead of dead-ending as "no actionable keywords".
    if not bucket and issue_id in _PENDING_INSTANCE_CLARIFICATION and _quality_hint_from_text(last):
        bucket = _PENDING_INSTANCE_CLARIFICATION[issue_id]["bucket"]
        log.info("Issue %s: clarification reply resolves to remembered bucket=%s", issue_id, bucket)

    # No bucket → coach the user if coaching is enabled
    if not bucket:
        # In issue-type mode the comment/keywords are irrelevant; don't post the
        # keyword-coaching tip (it would be misleading).
        if cfg.ISSUE_TYPE_AS_BUCKET:
            log.info("Issue-type mode: no usable issue type; no action")
            return {"ok": True, "detail": "ignored: no usable issue type"}
        log.info("No actionable keywords found")
        
        # Coaching: suggest keywords when none match, based on issue type
        if COMMENT_ON_ACTION and issue_id:
            # Get the issue type from the enriched payload
            issue_type = (enriched_payload.get("issue") or {}).get("issue_type", "").lower()
            
            if media_type == "movie":
                if issue_type == "video":
                    keywords = list(MOV_VIDEO)[:5]
                elif issue_type == "audio":
                    keywords = list(MOV_AUDIO)[:5]
                elif issue_type == "subtitle":
                    keywords = list(MOV_SUBS)[:5]
                elif issue_type == "other":
                    keywords = list(MOV_OTHER)[:5]
                else:
                    # If issue type unknown, show a mix but prioritize common ones
                    keywords = list(MOV_VIDEO)[:2] + list(MOV_AUDIO)[:2] + list(MOV_WRONG)[:2]
                    
            elif media_type in ("tv", "series"):
                if issue_type == "video":
                    keywords = list(TV_VIDEO)[:5]
                elif issue_type == "audio":
                    keywords = list(TV_AUDIO)[:5]
                elif issue_type == "subtitle":
                    keywords = list(TV_SUBS)[:5]
                elif issue_type == "other":
                    keywords = list(TV_OTHER)[:5]
                else:
                    # If issue type unknown, show a mix but prioritize common ones
                    keywords = list(TV_VIDEO)[:2] + list(TV_AUDIO)[:2] + list(TV_WRONG)[:2]
            else:
                keywords = ["specific issue keywords"]
            
            if keywords:
                keyword_list = "', '".join(keywords)
                coach_msg = f"{PREFIX} Tip for {issue_type} issues: Include keywords like '{keyword_list}' for automatic fixes."
            else:
                coach_msg = f"{PREFIX} Tip: Include specific {issue_type} issue keywords for automatic fixes."
            
            log.info("Posting coaching comment for missing %s keywords", issue_type)
            await jelly_comment(issue_id, coach_msg)
        
        return {"ok": True, "detail": "ignored: no actionable keywords"}

    # Multi-instance 4K ambiguity: confirmed against real Seerr data that a
    # title available on both a standard and 4K instance reports BOTH
    # serviceId and serviceId4k on the very same issue, with nothing on the
    # issue itself saying which version the report concerns — Seerr attaches
    # issues to the title, not to a specific quality tier. Rather than guess
    # (and risk "fixing" a copy that was never broken while the real one stays
    # broken), look for an explicit quality keyword in the reporter's own
    # comment; if it's not there, ask instead of acting.
    episode_text = ". ".join([
        last or "",
        str(enriched_payload.get("message") or ""),
        str(enriched_payload["issue"].get("message") or ""),
        str((enriched_payload.get("comment") or {}).get("comment_message") or ""),
    ])
    if needs_clarification:
        sid = media.get("serviceId")
        sid4k = media.get("serviceId4k")
        title_hint = media.get("title") or media.get("name") or "this title"
        # A reply such as "4K" must not turn a list of episodes into a whole season.
        pending = _PENDING_INSTANCE_CLARIFICATION.get(issue_id) or {"bucket": bucket, "title": title_hint}
        if media_type in ("tv", "series") and not pending.get("episodes"):
            reported = enriched_payload["issue"]
            season = _to_int_or_none(reported.get("problemSeason", reported.get("affectedSeason")))
            try:
                pending["episodes"] = _parse_episode_list_from_text(episode_text, season)
            except ValueError:
                return {"ok": True, "detail": "ignored: ambiguous episode list"}
        _PENDING_INSTANCE_CLARIFICATION[issue_id] = pending
        log.info("Issue %s: ambiguous instance (serviceId=%s serviceId4k=%s) — asking reporter to clarify",
                 issue_id, sid, sid4k)
        if COMMENT_ON_ACTION:
            msg = (
                f"{PREFIX} {title_hint} is available on both a standard and a 4K library here, and I "
                f"can't tell which one this report is about. Reply with \"4k\" or \"standard\" and I'll "
                f"pick this up from there."
            )
            await jelly_comment(issue_id, msg)
        return {"ok": True, "detail": "ignored: ambiguous instance (4k vs standard), awaiting clarification"}

    if _under_cooldown(issue_id):
        return {"ok": True, "detail": "ignored: cooldown"}

    # Resolved (possibly via a clarification reply) — clear any pending entry.
    clarification = _PENDING_INSTANCE_CLARIFICATION.pop(issue_id, None)

    # === MOVIES ===
    if media_type == "movie":
        if not tmdb:
            log.info("Movie issue lacks TMDB; skipping.")
            return {"ok": True, "detail": "ignored: missing tmdb id"}

        try:
            movie = await R.get_movie_by_tmdb(int(tmdb), instance=instance)
        except InstanceNotConfiguredError as e:
            log.warning("Movie issue %s targets unconfigured Radarr instance %s: %s", issue_id, instance, e)
            if COMMENT_ON_ACTION:
                await jelly_comment(issue_id, f"{PREFIX} This request is on a Radarr instance (index {instance}) "
                                    f"that isn't configured on remediarr — an admin needs to add "
                                    f"RADARR_URL_{instance}/RADARR_API_KEY_{instance}. Leaving this issue open.")
            return {"ok": True, "detail": f"ignored: radarr instance {instance} not configured"}
        if not movie:
            log.info("Radarr: movie not found locally; skipping.")
            return {"ok": True, "detail": "ignored: movie not in radarr"}

        log.info("Processing movie %s (%s) with bucket: %s (instance=%s)", movie["id"], movie.get("title"), bucket, instance)

        await _handle_movie(issue_id, movie, bucket, instance=instance)
        _bump_cooldown(issue_id)
        return {"ok": True, "detail": f"movie handled: {bucket}"}

    # === TV ===
    elif media_type in ("tv", "series"):
        if not tvdb:
            log.info("TV issue missing tvdbId; skipping.")
            return {"ok": True, "detail": "ignored: missing tvdb id"}

        try:
            # Use the robust extraction method from original app.py with enriched payload
            # episode=0 is the sentinel meaning "all episodes in season"
            series_id, series, season, episode = await _tv_episode_from_payload(enriched_payload, instance=instance)
            log.info("Successfully extracted TV context: series_id=%s, S%02d E%s (instance=%s)",
                     series_id, season, "all" if episode == 0 else f"{episode:02d}", instance)
        except InstanceNotConfiguredError as e:
            log.warning("TV issue %s targets unconfigured Sonarr instance %s: %s", issue_id, instance, e)
            if COMMENT_ON_ACTION:
                await jelly_comment(issue_id, f"{PREFIX} This request is on a Sonarr instance (index {instance}) "
                                    f"that isn't configured on remediarr — an admin needs to add "
                                    f"SONARR_URL_{instance}/SONARR_API_KEY_{instance}. Leaving this issue open.")
            return {"ok": True, "detail": f"ignored: sonarr instance {instance} not configured"}
        except AllSeasonsAmbiguousError as e:
            log.info("TV extraction skipped: %s", e)
            if COMMENT_ON_ACTION:
                if e.season_count == 0:
                    msg = (
                        f"{PREFIX} All Seasons was reported for '{e.title}', but no "
                        f"episode files were found on disk — nothing to remediate. If "
                        f"specific episodes are missing, please report the specific "
                        f"season/episode instead."
                    )
                else:
                    msg = (
                        f"{PREFIX} This issue targets **all {e.season_count} seasons** of "
                        f"'{e.title}' — too destructive to remediate automatically. "
                        f"Please file separate issues for specific seasons or episodes."
                    )
                await jelly_comment(issue_id, msg)
            if CLOSE_ISSUES:
                closed = await jelly_close(issue_id)
                log.info("Issue %s close attempt: %s", issue_id, "success" if closed else "failed")
            return {"ok": True, "detail": f"ignored: {e}"}
        except (ValueError, Exception) as e:
            log.info("TV extraction failed: %s", str(e))
            return {"ok": True, "detail": f"ignored: {str(e)}"}

        if episode == 0:
            try:
                specific_eps = _parse_episode_list_from_text(episode_text, season)
            except ValueError:
                return {"ok": True, "detail": "ignored: ambiguous episode list"}
            if clarification and clarification.get("episodes"):
                if specific_eps and specific_eps != clarification["episodes"]:
                    return {"ok": True, "detail": "ignored: episode selection changed"}
                specific_eps = clarification["episodes"]

            if specific_eps:
                log.info("Found specific episodes in text for S%02d: %s — handling individually", season, specific_eps)
                await _handle_tv_specific_episodes(issue_id, series, season, specific_eps, bucket, instance=instance)
                _bump_cooldown(issue_id)
                return {"ok": True, "detail": f"tv specific episodes handled: {bucket}"}

            log.info("Processing TV series %s (%s) S%02d (all episodes) with bucket: %s",
                     series_id, series.get("title"), season, bucket)
            await _handle_tv_season(issue_id, series, season, bucket, instance=instance)
            _bump_cooldown(issue_id)
            return {"ok": True, "detail": f"tv season handled: {bucket}"}

        episode_ids = await S.episode_ids_for(series_id, season, episode, instance=instance)
        if not episode_ids:
            log.info("Sonarr: no episode ids for S%02dE%02d", season, episode)
            return {"ok": True, "detail": "ignored: episode not present"}

        log.info("Processing TV series %s (%s) S%02dE%02d with bucket: %s",
                 series_id, series.get("title"), season, episode, bucket)

        await _handle_tv(issue_id, series, season, episode, episode_ids, bucket, instance=instance)
        _bump_cooldown(issue_id)
        return {"ok": True, "detail": f"tv handled: {bucket}"}

    log.info("Unknown media_type=%r; ignoring.", media_type)
    return {"ok": True, "detail": "ignored: unknown media_type"}

# Remediarr

**Automated issue resolution for Jellyseerr/Seerr via Sonarr & Radarr webhooks**

> ⚠️ **Work in Progress**: Remediarr is under active development. Configuration options, API endpoints, and behavior may change between versions. Please check the changelog and update your configuration when upgrading. Feedback and bug reports are welcome!

Remediarr is a webhook service that automatically fixes common media issues reported through Jellyseerr or Seerr (they share the same API, so both are supported). When users report problems like "no audio" or "wrong movie", Remediarr detects the keywords, deletes problematic files, triggers new downloads, and closes the issue—all without manual intervention.

## Features

- Jellyseerr and Seerr both work out of the box — same API, so `SEERR_URL`/`SEERR_API_KEY` covers either one.
- Point Seerr at more than one Sonarr/Radarr (a separate strm library, a 4K instance, etc.) and Remediarr routes each fix to the right one automatically once the instances are configured.
- Handles audio, video, subtitle, and wrong-movie/wrong-episode issues for both movies and TV, with season/episode detection.
- Recognizes issue types from the comment text, or — if you turn on `ISSUE_TYPE_AS_BUCKET` — just uses the Jellyseerr/Seerr issue **Type** and skips keyword matching entirely.
- Can hold an issue open until Sonarr actually confirms the replacement imported (`CONFIRM_REPLACEMENT_IMPORT`) instead of closing optimistically.
- Suggests the right keywords when a user's comment doesn't match anything.
- Won't process its own comments or already-resolved issues.
- Optional Gotify/Apprise notifications, HMAC or header-based webhook auth, built on FastAPI.

## How It Works

1. **User reports issue** in Jellyseerr: "no audio in S02E05"
2. **Jellyseerr sends webhook** to Remediarr with issue details
3. **Remediarr processes** the comment, detects "audio" keyword
4. **Finds the episode** in Sonarr using TVDB ID and season/episode
5. **Deletes bad file** and triggers new download in Sonarr
6. **Comments on issue**: "S02E05: replaced file; new download grabbed"
7. **Closes the issue** automatically

> **Type-driven mode (opt-in):** set `ISSUE_TYPE_AS_BUCKET=true` and step 3 uses the issue **Type** (Audio/Video/Subtitle/Other) instead of comment keywords — the comment is ignored. Audio/Video/Subtitle delete + re-search; Other searches only.

> **Confirm-on-import (opt-in):** set `CONFIRM_REPLACEMENT_IMPORT=true` and steps 6–7 are deferred — Remediarr posts an interim comment and closes only when Sonarr's On-Import webhook confirms the new file actually landed on disk (see the [setup note](#optional-settings) below).

> **Multi-instance (automatic, if configured):** step 4 checks the *specific* Sonarr/Radarr instance Seerr reports the media as living on, not always the default — see [Multiple Sonarr/Radarr Instances](#multiple-sonarrradarr-instances) below. Nothing to do per-request; this runs on every issue once the instances are configured.

## Quick Start

### Docker Compose (Recommended)

```yaml
version: '3.8'
services:
  remediarr:
    image: ghcr.io/sbcrumb/remediarr:latest
    container_name: remediarr
    ports:
      - "8189:8189"
    environment:
      # Required - Your service URLs and API keys
      - SONARR_URL=http://sonarr:8989
      - SONARR_API_KEY=your-sonarr-api-key
      - RADARR_URL=http://radarr:7878  
      - RADARR_API_KEY=your-radarr-api-key
      - SEERR_URL=http://seerr:5055
      - SEERR_API_KEY=your-seerr-api-key
      
      # Optional - Bazarr subtitle integration
      - BAZARR_URL=http://bazarr:6767
      - BAZARR_API_KEY=your-bazarr-api-key
      
      # Optional - Notifications
      - GOTIFY_URL=https://gotify.example.com
      - GOTIFY_TOKEN=your-gotify-token
      
      # Optional - Security
      - WEBHOOK_SHARED_SECRET=your-shared-secret
      
    restart: unless-stopped
```

### Manual Docker

```bash
docker run -d \
  --name remediarr \
  -p 8189:8189 \
  -e SONARR_URL=http://sonarr:8989 \
  -e SONARR_API_KEY=your-api-key \
  -e RADARR_URL=http://radarr:7878 \
  -e RADARR_API_KEY=your-api-key \
  -e SEERR_URL=http://seerr:5055 \
  -e SEERR_API_KEY=your-api-key \
  -e BAZARR_URL=http://bazarr:6767 \
  -e BAZARR_API_KEY=your-api-key \
  ghcr.io/sbcrumb/remediarr:latest
```

## Jellyseerr/Seerr Configuration

Configure webhooks in **Jellyseerr/Seerr → Settings → Notifications → Webhooks**:

### Webhook Settings
- **Webhook URL**: `http://your-server:8189/webhook/jellyseerr`
  - Yes, the path says `jellyseerr` even if you're running Seerr — the endpoint name wasn't changed to avoid breaking existing webhook configs, but it works identically for both.
- **Request Method**: `POST`
- **Notification Types**: Check **only** "Issue Reported" (other types will cause loops)

### JSON Payload
```json
{
  "event": "{{event}}",
  "subject": "{{subject}}",
  "message": "{{message}}",
  "media": {
    "media_type": "{{media_type}}",
    "tmdbId": "{{media_tmdbid}}",
    "tvdbId": "{{media_tvdbid}}",
    "seasonNumber": "{{season_number}}",
    "episodeNumber": "{{episode_number}}"
  },
  "issue": {
    "issue_id": "{{issue_id}}",
    "issue_type": "{{issue_type}}",
    "issue_status": "{{issue_status}}",
    "problemSeason": "{{affected_season}}",
    "problemEpisode": "{{affected_episode}}"
  },
  "comment": {
    "comment_message": "{{comment_message}}"
  }
}
```

> **Important**: Only enable "Issue Reported" notifications to prevent processing loops

## Configuration

Remediarr is configured entirely through environment variables. See the [complete configuration guide](.env.example) for all options.

### Required Settings

| Variable | Description | Example |
|----------|-------------|---------|
| `SONARR_URL` | Sonarr base URL | `http://sonarr:8989` |
| `SONARR_API_KEY` | Sonarr API key | `abc123...` |
| `RADARR_URL` | Radarr base URL | `http://radarr:7878` |
| `RADARR_API_KEY` | Radarr API key | `def456...` |
| `SEERR_URL` | Jellyseerr/Seerr base URL (legacy `JELLYSEERR_URL` still works) | `http://seerr:5055` |
| `SEERR_API_KEY` | Jellyseerr/Seerr API key (legacy `JELLYSEERR_API_KEY` still works) | `ghi789...` |

### Multiple Sonarr/Radarr Instances

Seerr supports pointing at more than one Sonarr/Radarr instance — a separate "strm"/rclone-mounted library, a 4K instance, or any other reason to run more than one. If your media is split across multiple instances, add them here (numbered starting at 1 — `SONARR_URL`/`RADARR_URL` above are always instance 0):

| Variable | Description | Example |
|----------|-------------|---------|
| `SONARR_URL_1`, `SONARR_API_KEY_1`, `SONARR_HTTP_TIMEOUT_1` | A second Sonarr instance. Add `_2`, `_3`, etc. for more. | `http://sonarr-strm:8989` |
| `RADARR_URL_1`, `RADARR_API_KEY_1`, `RADARR_HTTP_TIMEOUT_1` | A second Radarr instance. Add `_2`, `_3`, etc. for more. | `http://radarr-strm:7878` |

**Important — the numbering must match the order the instances were added in Seerr's own Settings → Services.** Seerr's issue API tells Remediarr which instance a report's media belongs to by index (`0`, `1`, `2`, …) in that same order — there's no other stable way to identify which instance is which. If you reorder, add, or remove an instance in Seerr later, update the numbering here to match, or Remediarr will route to the wrong Sonarr/Radarr.

**If Remediarr sees an instance index it has no config for** (e.g. a 3rd instance was added in Seerr but `SONARR_URL_2`/`RADARR_URL_2` was never added here), it doesn't silently default to instance 0 — it comments on the issue explaining which instance is unconfigured and what env vars to add, and leaves the issue open rather than guessing. Single-instance setups (just `SONARR_URL`/`RADARR_URL`, no `_1`/`_2` suffix) are completely unaffected and behave exactly as before.

**Finding your index numbers:** open Seerr's **Settings → Services** and count from the top, starting at 0, separately for Sonarr and Radarr — the order they're listed there is the order Seerr reports them in, and the only order that matters. There's nothing to check on the Remediarr side beyond making sure your `_1`/`_2` env vars match that same order.

**Day-to-day, there's nothing extra to do.** Once the instances are configured, routing is automatic on every issue — users report problems exactly the same way regardless of which instance their media lives on. `GET /health/detailed` also checks every configured instance, not just the default, so a misconfigured second instance shows up there before it shows up as a routing failure.

**If a title exists on both a standard and a 4K instance**, Seerr reports the media as belonging to both at once, with nothing in the issue itself saying which version the report actually concerns — confirmed against real Seerr data, not assumed. Rather than guess (and risk "fixing" a copy that was never broken), Remediarr comments on the issue asking the reporter to reply with `4k` or `standard`, then picks up the fix from that reply. The keywords it looks for are customizable via `QUALITY_4K_KEYWORDS`/`QUALITY_STANDARD_KEYWORDS` (see [Keyword Customization](#keyword-customization)) — the reply can also just be included in the original report if the reporter already knows which version they mean, skipping the extra round-trip. Titles that only exist on one instance are unaffected.

### Optional Settings

| Variable | Description | Example |
|----------|-------------|---------|
| `BAZARR_URL` | Bazarr base URL (for subtitle management) | `http://bazarr:6767` |
| `BAZARR_API_KEY` | Bazarr API key | `jkl012...` |
| `BAZARR_SUBTITLE_LANGUAGES` | Comma-separated ISO 639-1 language codes controlling which subtitle language(s) Bazarr searches for. | `en` |
| `BAZARR_FORCE_REDOWNLOAD` | When `true`, deletes existing subtitles before searching so a bad/out-of-sync subtitle gets replaced instead of left in place. Default `false` (only searches when subtitles are missing). | `false` |
| `ISSUE_TYPE_AS_BUCKET` | When `true`, the Jellyseerr/Seerr issue **Type** (Audio/Video/Subtitle/Other) drives the action and the **comment is ignored** — users can report an issue by type alone with no keywords required. Audio/Video/Subtitle → delete + re-search; Other → search only. The `*_KEYWORDS` lists are unused while this is on. Default `false`. | `false` |
| `CONFIRM_REPLACEMENT_IMPORT` | When `true`, Remediarr holds an issue open after triggering a re-download and only comments + closes once the replacement is confirmed imported. TV issues wait for Sonarr's On Import webhook; movie issues wait for Radarr's. If the download never lands, the issue stays open as a signal for manual follow-up. Requires the webhook setup below for each arr you want to confirm. Default `false`. | `false` |
| `BLOCKLIST_ON_REPLACE` | When `true`, Remediarr marks the grab that produced the bad file as **failed** in Radarr/Sonarr before deleting it, which adds that release to the arr's **Blocklist**. The re-search then skips it instead of potentially grabbing the same broken release again. Blocklisting matches an exact release, not the content — a different upload of the same bad encode can still return. Entries stay until removed in *Activity → Blocklist*. Default `false`. | `false` |
| `REMEDIARR_ISSUE_COOLDOWN_SEC` | Minimum seconds between remediation attempts on the same issue — protects against webhook loops/spam re-triggering the same fix. Default `90`. | `90` |
| `STARTUP_HEALTH_CHECK_RETRIES` | How many times to retry each Sonarr/Radarr/Bazarr health check at startup before giving up. Default `3`. | `3` |
| `STARTUP_HEALTH_CHECK_DELAY` | Seconds to wait between startup health check retries. Default `10`. | `10` |

> **Running multiple Sonarr/Radarr instances?** Keep your existing `/webhook/sonarr` and `/webhook/radarr` URLs. Configure a webhook on each server. Remediarr checks the application URL and instance name against your configured servers. If those are inconclusive, it checks the TMDB ID (movies) or TVDB ID (series) and the local ID across the possible libraries. A missing response does not rule out a server.
>
> You can also give each server its own URL by appending its [instance number](#multiple-sonarrradarr-instances). Use the same number as the configured server, starting at `0`. Shared and numbered URLs can be used together.

| Server | Shared URL path | Individual URL path |
| --- | --- | --- |
| `RADARR_URL` | `/webhook/radarr` | `/webhook/radarr/0` |
| `RADARR_URL_1` | `/webhook/radarr` | `/webhook/radarr/1` |
| `SONARR_URL` | `/webhook/sonarr` | `/webhook/sonarr/0` |
| `SONARR_URL_1` | `/webhook/sonarr` | `/webhook/sonarr/1` |

If the sender is ambiguous or the identifiers disagree, Remediarr logs a warning and leaves the report open. Give each server a unique instance name or use numbered URLs when both libraries have identical IDs.

#### Setting up the Sonarr webhook (required for `CONFIRM_REPLACEMENT_IMPORT=true`)

When `CONFIRM_REPLACEMENT_IMPORT` is enabled, Remediarr needs Sonarr to notify it when a replacement file has been imported. Set this up once **per Sonarr instance**:

1. In Sonarr, go to **Settings → Connect → + (Add)**
2. Choose **Webhook**
3. Fill in the fields:
   - **Name:** `Remediarr`
   - **URL:** `http://<remediarr-host>:8189/webhook/sonarr`
   - **Method:** `POST`
4. Enable these triggers:
   - ✅ **On Import**
   - ✅ **On Upgrade**
   - ✅ **On Import Complete**
5. If you have `WEBHOOK_HEADER_NAME` and `WEBHOOK_HEADER_VALUE` set, add the same header under **Advanced → Headers** in Sonarr. This is the only auth available on this endpoint — the HMAC secret used by Jellyseerr/Seerr does not apply here as Sonarr Connect does not support it.
6. Save and use the **Test** button to verify Sonarr can reach Remediarr.

> **Note:** Remediarr must be running as a single worker. If you run multiple workers (e.g. `gunicorn --workers 2`), pending import state is not shared between them and issues may not close correctly.

#### Setting up the Radarr webhook (required for `CONFIRM_REPLACEMENT_IMPORT=true` on movies)

Same as Sonarr above — set this up **per Radarr instance** if you run more than one.

1. In Radarr, go to **Settings → Connect → + (Add)**
2. Choose **Webhook**
3. Fill in the fields:
   - **Name:** `Remediarr`
   - **URL:** `http://<remediarr-host>:8189/webhook/radarr`
   - **Method:** `POST`
4. Enable these triggers:
   - ✅ **On Import**
   - ✅ **On Upgrade**
5. If you have `WEBHOOK_HEADER_NAME` and `WEBHOOK_HEADER_VALUE` set, add the same header under **Advanced → Headers** in Radarr.
6. Save and use the **Test** button to verify Radarr can reach Remediarr.

### Keyword Customization

You can customize which keywords trigger each action type:

```bash
# TV Show Keywords
TV_AUDIO_KEYWORDS="no audio,no sound,missing audio,audio issue,wrong language"
TV_VIDEO_KEYWORDS="no video,video glitch,black screen,stutter,pixelation"  
TV_SUBTITLE_KEYWORDS="missing subs,no subtitles,bad subtitles,wrong subs"
TV_OTHER_KEYWORDS="buffering,playback error,corrupt file"
TV_WRONG_KEYWORDS="wrong episode,incorrect episode,wrong show,incorrect show"

# Movie Keywords  
MOVIE_AUDIO_KEYWORDS="no audio,no sound,audio issue,wrong language"
MOVIE_VIDEO_KEYWORDS="no video,video missing,bad video,black screen"
MOVIE_SUBTITLE_KEYWORDS="missing subs,no subtitles,bad subtitles"
MOVIE_OTHER_KEYWORDS="buffering,playback error,corrupt file"
MOVIE_WRONG_KEYWORDS="wrong movie,incorrect movie,not the right movie"

# Quality clarification keywords (only used when a title exists on both a
# standard and 4K instance — see "Multiple Sonarr/Radarr Instances" above)
QUALITY_4K_KEYWORDS="4k,4 k,uhd,2160p"
QUALITY_STANDARD_KEYWORDS="1080p,1080,standard,regular,non-4k,non 4k,sd version,normal quality"
```

### Security Options

```bash
# HMAC signature verification (recommended)
WEBHOOK_SHARED_SECRET="your-secret-key"

# Or custom header authentication
WEBHOOK_HEADER_NAME="X-Custom-Auth"
WEBHOOK_HEADER_VALUE="your-auth-token"
```

## Supported Issue Types

Audio, video, and subtitle problems trigger a delete + re-download — for both movies and TV, and subtitles go through Bazarr instead if it's configured (see below). Wrong movie/episode reports do the same. Anything else ("buffering", "corrupt file," whatever `*_OTHER_KEYWORDS` covers) triggers a new search only, no deletion. Exact keywords are customizable — see [Keyword Customization](#keyword-customization) for the real lists.

## Bazarr Integration

When Bazarr is configured (`BAZARR_URL` and `BAZARR_API_KEY` set), subtitle issues go through Bazarr instead of a full re-download — for movies it deletes the existing (bad) subtitle first, for TV it triggers a search for that episode. If Bazarr's down or the search fails, it falls back to the normal delete-and-redownload path.

## User Coaching

When users don't include recognizable keywords, Remediarr posts helpful suggestions:

**User comment**: "this doesn't work"  
**Remediarr response**: "Tip for other issues: Include keywords like 'buffering', 'corrupt file', 'playback error' for automatic fixes."

## Notifications

By default, a healthcheck notification is sent on every application startup. This behavior can be disabled by adding the following:

```bash
DISABLE_STARTUP_NOTIFICATION=true
```

### Gotify
```bash
GOTIFY_URL=https://gotify.example.com
GOTIFY_TOKEN=AbCdEf123456
GOTIFY_PRIORITY=5
```

### Apprise (Discord, Slack, Telegram, etc.)
```bash
# Multiple URLs separated by semicolons (not commas — some Apprise URLs
# use commas in their own query parameters, e.g. "?format=markdown,text")
APPRISE_URLS="discord://webhook_id/webhook_token;slack://hook_url"
```

## API Endpoints

- `GET /` - Basic status and version info
- `GET /health` - Simple health check  
- `GET /health/detailed` - Health check including external services — every configured Sonarr/Radarr instance, not just the default
- `POST /webhook/jellyseerr` - Main webhook endpoint (this path name is unchanged for backward compat, but it's the correct endpoint for Seerr too — Jellyseerr and Seerr send the same payload)
- `POST /webhook/sonarr` or `POST /webhook/sonarr/{instance}` - Sonarr "On Import" webhook (used only when `CONFIRM_REPLACEMENT_IMPORT=true`)
- `POST /webhook/radarr` or `POST /webhook/radarr/{instance}` - Radarr "On Import" webhook (used only when `CONFIRM_REPLACEMENT_IMPORT=true`)
- `GET /docs` - Interactive API documentation

## Troubleshooting

### Common Issues

**"Missing tvdbId/season/episode" error**
- Ensure your Jellyseerr/Seerr webhook payload includes all the template variables
- Check that the issue was reported with season/episode information

**Issues not auto-closing**
- Some Jellyseerr/Seerr versions don't support the close API endpoint
- Disable with `SEERR_CLOSE_ISSUES=false` if needed
- Remediarr will still comment when actions are taken

**Webhook loops**  
- Only enable "Issue Reported" in Jellyseerr/Seerr webhook settings
- Don't enable "Issue Comment" or other event types

**Files not found in Sonarr/Radarr**
- Verify the content exists in your *arr apps
- Check that TVDB/TMDB IDs match between Jellyseerr/Seerr and your *arr apps
- If you run multiple instances, confirm the content actually lives on the instance Seerr thinks it does (see [Multiple Sonarr/Radarr Instances](#multiple-sonarrradarr-instances))

**Issue left open with a comment about an unconfigured instance**
- Seerr reports an instance index Remediarr has no `SONARR_URL_N`/`RADARR_URL_N` for — add it, matching the order instances appear in Seerr's **Settings → Services**
- This is deliberate, fail-loud behavior, not a bug — Remediarr won't guess and silently check the wrong instance

**Issue left open asking "4k or standard?"**
- The title exists on both a standard and 4K instance and the report doesn't say which one is broken — see [Multiple Sonarr/Radarr Instances](#multiple-sonarrradarr-instances) above
- Reply on the issue with `4k` or `standard` (or a word from `QUALITY_4K_KEYWORDS`/`QUALITY_STANDARD_KEYWORDS`) and Remediarr picks up the fix from there
- Also deliberate, not a bug — same reasoning as the unconfigured-instance case above: Remediarr won't guess which copy to touch
- If `SEERR_COMMENT_ON_ACTION=false`, Remediarr still won't guess, but it also won't post the clarifying question — the issue just stays open silently. Check the logs for "asking reporter to clarify" to see this happening, or reply with the quality keyword directly based on which instance you know is affected.

**Issue stuck waiting for an import that already happened (`CONFIRM_REPLACEMENT_IMPORT`)**
- Check the log for an ambiguous sender or conflicting IDs. A successful webhook test confirms connectivity, but a test event has no movie or episode to match. If necessary, use the numbered URLs above.
- If Seerr fails to close an issue, the next matching import can retry the close. Confirmed imports are remembered for up to an hour (4,096 recent entries) to ignore duplicate notifications with a file or download ID.
- Remediarr tracks "awaiting import" state in memory only, per movie/episode. If the instance handling that file didn't have its own "On Import" webhook configured yet (see the per-instance note above if you run more than one Sonarr/Radarr), the confirmation that closes the issue never arrives — even though the file actually imported fine.
- Restarting the Remediarr container clears all pending "awaiting import" state. This is safe to do any time: it's purely in-memory, nothing else depends on it, and an issue with cleared pending state simply stays open rather than closing incorrectly — you may just need to close it manually if the underlying problem is already fixed.
- Fix the webhook on the instance that was missing it so this doesn't happen on the next remediation.

### Debug Mode
```bash
LOG_LEVEL=DEBUG
```

This enables detailed logging of webhook processing, keyword matching, and API calls.

## Development

### Local Development
```bash
git clone https://github.com/sbcrumb/remediarr.git
cd remediarr
cp .env.example .env
# Edit .env with your settings
python -m uvicorn app.main:app --reload --host 0.0.0.0 --port 8189
```

### Docker Development
```bash
docker build -t remediarr:dev .
docker run --rm -p 8189:8189 --env-file .env remediarr:dev
```

## Container Images

- **Latest stable**: `ghcr.io/sbcrumb/remediarr:latest`
- **Version tagged**: `ghcr.io/sbcrumb/remediarr:0.3.0` (matches the current `VERSION` file — check [releases](https://github.com/sbcrumb/remediarr/releases) for the latest)
- **Development**: `ghcr.io/sbcrumb/remediarr:dev`

## Contributing

1. Fork the repository
2. Create a feature branch off `dev`: `git checkout -b feature-name dev`
3. Make your changes
4. Add tests if applicable
5. Commit: `git commit -m 'Add feature'`
6. Push: `git push origin feature-name`  
7. Open a Pull Request **against `dev`**, not `main` — `main` only receives promotions from `dev`

Please update `.env.example` if you add new configuration options.

## License

This project is licensed under the GNU Affero General Public License v3.0 (AGPLv3) - see the [LICENSE](LICENSE) file for details.

Copyright (C) 2025-2026 SBCrumb and contributors.

AGPLv3 keeps the same permissions as before (use, modify, self-host, even sell) — it just requires that anyone who distributes a modified version, or runs it as a network service, also makes their modified source available. Previously released versions remain available under the MIT terms they were originally published under; this change applies going forward. See [#90](https://github.com/sbcrumb/remediarr/issues/90) for the relicensing discussion.

## Support

- **Issues**: [GitHub Issues](https://github.com/sbcrumb/remediarr/issues)
- **Discussions**: [GitHub Discussions](https://github.com/sbcrumb/remediarr/discussions)
- **Documentation**: Check the `.env.example` file for all configuration options

## 💖 Donations
If Remediarr saves you time managing media issues:

- [GitHub Sponsors](https://github.com/sponsors/sbcrumb)
- Bitcoin: `bc1qjc200yg9mc08uskmeka8zrjddp8lw2j6d8q0kn`

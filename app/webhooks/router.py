from __future__ import annotations

import hashlib
import hmac

from fastapi import APIRouter, Header, Request, HTTPException

from app.config import cfg
from app.logging import log
from app.services import radarr, sonarr
from app.webhooks.handlers import handle_jellyseerr, handle_sonarr_import, handle_radarr_import

router = APIRouter()


def _eq(a: str, b: str) -> bool:
    try:
        return hmac.compare_digest(a, b)
    except Exception:
        return False


def _verify_shared_secret(raw: bytes, sig_header: str | None) -> None:
    # Enforce ONLY if a non-empty secret is configured
    secret = (cfg.WEBHOOK_SHARED_SECRET or "").strip()
    if not secret:
        return

    if not sig_header or not sig_header.startswith("sha256="):
        log.warning("Webhook auth failed: missing/invalid X-Jellyseerr-Signature")
        raise HTTPException(status_code=401, detail="Missing/invalid signature")

    provided = sig_header.split("sha256=", 1)[1].strip()
    computed = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()

    if not _eq(provided, computed):
        log.warning("Webhook auth failed: signature mismatch")
        raise HTTPException(status_code=401, detail="Signature mismatch")


def _verify_header(req: Request) -> None:
    # Enforce ONLY if BOTH name AND value are non-empty
    name = (cfg.WEBHOOK_HEADER_NAME or "").strip()
    value = (cfg.WEBHOOK_HEADER_VALUE or "").strip()
    if not name or not value:
        return

    got = req.headers.get(name, "").strip()
    if not _eq(got, value):
        log.warning("Webhook auth failed: header %s mismatch (got=%r)", name, got)
        raise HTTPException(status_code=401, detail="Header check failed")


@router.post("/webhook/jellyseerr")
async def jellyseerr_webhook(
    req: Request,
    x_jellyseerr_signature: str | None = Header(default=None, convert_underscores=False),
):
    raw = await req.body()

    # Apply checks (only when actually configured)
    _verify_header(req)
    _verify_shared_secret(raw, x_jellyseerr_signature)

    payload = await req.json()
    return await handle_jellyseerr(payload)


async def _import_webhook(req: Request, service: str, instance: int | None = None) -> dict:
    # Sonarr and Radarr only support the shared header.
    _verify_header(req)
    try:
        payload = await req.json()
    except ValueError:
        raise HTTPException(400, "Invalid webhook JSON.") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "Expected a webhook object.")

    manager = sonarr if service == "sonarr" else radarr
    libraries = manager.instances()
    if instance is not None and instance not in libraries:
        raise HTTPException(404, f"Unknown {service.title()} instance.")

    # applicationUrl can differ from the internal address behind a proxy.
    # Only use an exact, unique match. Never make a request to the supplied URL.
    if instance is None and isinstance(payload.get("applicationUrl"), str):
        base = payload["applicationUrl"].rstrip("/") + "/api/v3"
        matches = [index for index, item in libraries.items() if item.base == base]
        if len(matches) == 1:
            instance = matches[0]

    handler = handle_sonarr_import if service == "sonarr" else handle_radarr_import
    return await handler(payload, instance=instance)


@router.post("/webhook/sonarr")
async def sonarr_webhook(req: Request):
    return await _import_webhook(req, "sonarr")


@router.post("/webhook/sonarr/{instance:int}")
async def sonarr_instance_webhook(req: Request, instance: int):
    return await _import_webhook(req, "sonarr", instance)


@router.post("/webhook/radarr")
async def radarr_webhook(req: Request):
    return await _import_webhook(req, "radarr")


@router.post("/webhook/radarr/{instance:int}")
async def radarr_instance_webhook(req: Request, instance: int):
    return await _import_webhook(req, "radarr", instance)

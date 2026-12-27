import os
from collections import OrderedDict
from unittest.mock import AsyncMock

import pytest

# app.config builds a Settings() at import time with required integration fields
# (SONARR_URL, etc.). Provide dummies so importing the modules under test does
# not fail during collection.
for _k, _v in {
    "SONARR_URL": "http://sonarr:8989",
    "SONARR_API_KEY": "x",
    "RADARR_URL": "http://radarr:7878",
    "RADARR_API_KEY": "x",
    "SEERR_URL": "http://seerr:5055",
    "SEERR_API_KEY": "x",
}.items():
    os.environ.setdefault(_k, _v)


@pytest.fixture
def import_client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.services.arr_instances import ArrInstance
    from app.webhooks import handlers as H, import_matching
    from app.webhooks.router import router

    monkeypatch.setattr(import_matching, "_recent", OrderedDict())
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

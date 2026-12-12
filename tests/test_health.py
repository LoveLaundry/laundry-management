"""/api/health reports real DB reachability; /api/live stays cheap."""
import asyncio
import json

import src.database.connection_manager as connection_manager
from src.main import health, live


def test_live_is_cheap():
    assert asyncio.run(live()) == {"status": "ok"}


def test_health_ok(monkeypatch):
    async def fake_ping(role="main"):
        return True

    monkeypatch.setattr(connection_manager, "ping", fake_ping)
    payload = asyncio.run(health())
    assert payload["status"] == "ok"
    assert payload["database"] == "main"
    assert payload["security"]["rate_limiting"] is True


def test_health_degraded(monkeypatch):
    async def fake_ping(role="main"):
        return False

    monkeypatch.setattr(connection_manager, "ping", fake_ping)
    payload = asyncio.run(health())
    assert payload["status"] == "degraded"
    assert payload["database"] == "unreachable"

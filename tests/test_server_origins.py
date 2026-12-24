"""Origin check on the UI WebSocket."""

import pytest

from tests.integration import importorskip
from triforce.server.origins import allowed_origins, origin_allowed

DH = {"DANTE_CHAT_BACKEND": "durablehand"}


def test_no_origin_is_a_local_client():
    assert origin_allowed(None, {}) and origin_allowed("", DH)


def test_default_origins():
    assert origin_allowed("http://127.0.0.1:5173", {})
    assert origin_allowed("HTTP://LOCALHOST:5173/", {})
    assert origin_allowed("file://", {})
    for bad in ("https://evil.example", "http://127.0.0.1:5173.evil.example",
                "http://127.0.0.1:9999", "null", "http://evil.example:5173"):
        assert not origin_allowed(bad, {}), bad


def test_durablehand_backend_drops_file_origin_by_default():
    assert not origin_allowed("file://", DH)
    assert origin_allowed("http://127.0.0.1:5173", DH)
    assert not origin_allowed("https://evil.example", DH)


def test_explicit_list_replaces_the_default():
    env = {**DH, "DANTE_UI_ALLOWED_ORIGINS": "file://, https://dante.local/"}
    assert allowed_origins(env) == ("file://", "https://dante.local")
    assert origin_allowed("file://", env) and origin_allowed("https://dante.local", env)
    assert not origin_allowed("http://127.0.0.1:5173", env)


def test_websocket_handshake_enforces_it(monkeypatch):
    importorskip("fastapi")
    importorskip("httpx")
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from triforce.server.app import create_app

    monkeypatch.setenv("DANTE_FORCE_SIMULATED", "1")
    monkeypatch.delenv("DANTE_UI_ALLOWED_ORIGINS", raising=False)
    client = TestClient(create_app())
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws", headers={"origin": "https://evil.example"}):
            pass
    with client.websocket_connect("/ws", headers={"origin": "http://127.0.0.1:5173"}) as ws:
        assert ws.receive_json()["type"] == "server.hello"
    with client.websocket_connect("/ws") as ws:
        assert ws.receive_json()["type"] == "server.hello"

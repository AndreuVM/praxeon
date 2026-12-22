"""Aplicación de escritorio: servidor local autenticado con token efímero."""

from tests._frontend import requires_frontend
import json
import urllib.error
import urllib.request

import pytest

from praxeon.desktop.app import LOOPBACK, find_free_port, frontend_available, start_local_server


def _get(url, token=None):
    req = urllib.request.Request(url)
    if token:
        req.add_header("X-API-Key", token)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


@pytest.fixture
def local_server(monkeypatch):
    for key in ("PRAXEON_API_KEY", "PRAXEON_SECRET_KEY", "PRAXEON_CORS_ORIGINS", "PRAXEON_PROFILE"):
        monkeypatch.delenv(key, raising=False)
    server = start_local_server()
    yield server
    server.stop()


def test_find_free_port_is_usable():
    assert 1024 <= find_free_port() <= 65535


def test_local_server_binds_loopback_and_requires_token(local_server):
    assert local_server.host == LOOPBACK == "127.0.0.1"
    status, _ = _get(f"{local_server.base_url}/v1/sessions")
    assert status == 401
    status, body = _get(f"{local_server.base_url}/v1/sessions", token=local_server.token)
    assert status == 200 and json.loads(body)["success"] is True


def test_wrong_token_is_rejected(local_server):
    status, _ = _get(f"{local_server.base_url}/v1/sessions", token=local_server.token + "x")
    assert status == 401


def test_token_travels_in_fragment_only(local_server):
    assert "#token=" in local_server.window_url
    assert local_server.token not in local_server.base_url


def test_tokens_differ_between_launches(monkeypatch):
    for key in ("PRAXEON_API_KEY", "PRAXEON_SECRET_KEY", "PRAXEON_CORS_ORIGINS"):
        monkeypatch.delenv(key, raising=False)
    a = start_local_server()
    a.stop()
    b = start_local_server()
    b.stop()
    assert a.token != b.token


@requires_frontend
def test_frontend_is_packaged():
    assert frontend_available()


def test_stop_restores_environment(monkeypatch):
    monkeypatch.delenv("PRAXEON_API_KEY", raising=False)
    monkeypatch.setenv("PRAXEON_SECRET_KEY", "previo")
    import os
    server = start_local_server()
    assert os.environ["PRAXEON_API_KEY"] == server.token
    server.stop()
    assert "PRAXEON_API_KEY" not in os.environ
    assert os.environ["PRAXEON_SECRET_KEY"] == "previo"


def test_stable_port_is_reused_between_launches_so_ui_preferences_survive(tmp_path, monkeypatch):
    """localStorage es por origen: con un puerto nuevo en cada arranque se perdían modelos, configuración y chats."""
    from praxeon.desktop.app import stable_port

    monkeypatch.setenv("PRAXEON_CACHE_DIR", str(tmp_path))
    first = stable_port()
    assert stable_port() == first                      # segundo arranque: el mismo puerto
    assert (tmp_path / "desktop.json").is_file()


def test_stable_port_falls_back_when_the_saved_one_is_taken(tmp_path, monkeypatch):
    import socket

    from praxeon.desktop.app import stable_port

    monkeypatch.setenv("PRAXEON_CACHE_DIR", str(tmp_path))
    first = stable_port()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
        blocker.bind(("127.0.0.1", first))             # otro proceso ocupa el puerto guardado
        second = stable_port()
    assert second != first
    assert stable_port() == second                     # y el nuevo queda recordado


def test_window_storage_is_persistent_not_private():
    import inspect

    from praxeon.desktop import app

    src = inspect.getsource(app.run_window)
    assert "private_mode=False" in src and "storage_path=" in src


def test_open_external_url_allows_only_safe_http_and_https():
    from praxeon.desktop.app import open_external_url

    opened: list[tuple[str, int]] = []

    def fake_open(url: str, new: int = 0) -> bool:
        opened.append((url, new))
        return True

    assert open_external_url("https://example.com/docs?q=1", opener=fake_open) is True
    assert open_external_url("http://127.0.0.1:5173/test", opener=fake_open) is True
    assert opened == [
        ("https://example.com/docs?q=1", 2),
        ("http://127.0.0.1:5173/test", 2),
    ]

    for unsafe in (
        "",
        "javascript:alert(1)",
        "file:///C:/Windows/System32/cmd.exe",
        "data:text/html,<script>alert(1)</script>",
        "mailto:user@example.com",
        "https://example.com/\nnewline",
        "https://example.com/" + ("a" * 2100),
        "https:///no-host",
    ):
        assert open_external_url(unsafe, opener=fake_open) is False
    assert len(opened) == 2


def test_desktop_api_exposes_open_external():
    import inspect

    from praxeon.desktop import app

    src = inspect.getsource(app.run_window)
    assert "def open_external(" in src and "open_external_url(" in src

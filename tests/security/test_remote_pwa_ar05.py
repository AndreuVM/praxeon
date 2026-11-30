"""Pruebas de entrega estática PWA desde FastAPI (AR-05 · RM-006 + Web Push).

Verifica que el servidor sirve `manifest.webmanifest`, los iconos PNG y `sw.js` con
cabecera `Cache-Control: no-cache` y el tipo MIME correcto para instalabilidad PWA,
que `sw.js` no cachea rutas `/v1/` ni `/ws/`, y que registra manejadores `push` y `notificationclick`.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from praxeon.server.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_PUBLIC = REPO_ROOT / "web" / "public"
WEB_DIST = REPO_ROOT / "web" / "dist"


def test_pwa_manifest_and_sw_assets_valid_in_public() -> None:
    manifest_path = WEB_PUBLIC / "manifest.webmanifest"
    sw_path = WEB_PUBLIC / "sw.js"
    assert manifest_path.is_file()
    assert sw_path.is_file()
    assert (WEB_PUBLIC / "icon-192.png").is_file()
    assert (WEB_PUBLIC / "icon-512.png").is_file()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["name"] == "PRAXEON"
    assert manifest["display"] == "standalone"
    assert manifest["start_url"] == "/"
    sizes = {icon["sizes"] for icon in manifest["icons"]}
    assert "192x192" in sizes
    assert "512x512" in sizes

    sw_code = sw_path.read_text(encoding="utf-8")
    assert "'/v1/'" in sw_code
    assert "'/ws/'" in sw_code
    assert "isForbiddenPath" in sw_code
    assert "addEventListener('push'" in sw_code
    assert "addEventListener('notificationclick'" in sw_code
    assert "showNotification" in sw_code


def test_fastapi_serves_pwa_manifest_and_sw_with_no_cache(monkeypatch) -> None:
    if not (WEB_DIST / "manifest.webmanifest").is_file():
        # Requiere que el build de frontend exista en web/dist
        return

    monkeypatch.setenv("PRAXEON_API_KEY", "test_pwa_key_1234567890abcdef")
    app = create_app()
    with TestClient(app) as client:
        res_manifest = client.get("/manifest.webmanifest")
        assert res_manifest.status_code == 200
        assert "manifest+json" in res_manifest.headers.get("content-type", "")
        assert res_manifest.headers.get("cache-control") == "no-cache"
        data = res_manifest.json()
        assert data["name"] == "PRAXEON"

        res_sw = client.get("/sw.js")
        assert res_sw.status_code == 200
        assert res_sw.headers.get("cache-control") == "no-cache"
        assert "praxeon-shell-v1" in res_sw.text

        res_icon = client.get("/icon-192.png")
        assert res_icon.status_code == 200
        assert res_icon.content[:8] == b"\x89PNG\r\n\x1a\n"

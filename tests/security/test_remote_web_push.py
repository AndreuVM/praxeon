"""Pruebas de seguridad e integración para notificaciones Web Push móviles (VAPID + RFC 8291)."""

from __future__ import annotations

import json
import secrets
import time
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi.testclient import TestClient

from praxeon.domain.events import EventType, make_event
from praxeon.runtime.event_bus import EventBus
from praxeon.server.app import create_app
from praxeon.server.dependencies import RuntimeApplicationService, set_runtime_service
from praxeon.server.services.remote_devices import RemoteDeviceService
from praxeon.server.services.web_push import (
    MobilePushNotifier,
    WebPushSender,
    WebPushValidationError,
    b64url_decode,
    b64url_encode,
    build_approval_push_payload,
    build_vapid_headers,
    encrypt_web_push_payload,
    validate_push_endpoint,
)

LOCAL_API_KEY = "praxeon-local-push-test-key-0001"


def _generate_ua_subscription(endpoint: str = "https://fcm.googleapis.com/fcm/send/test-sub-1") -> dict[str, Any]:
    ua_priv = ec.generate_private_key(ec.SECP256R1())
    ua_pub_raw = ua_priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    auth_raw = secrets.token_bytes(16)
    return {
        "ua_priv": ua_priv,
        "ua_pub_raw": ua_pub_raw,
        "auth_raw": auth_raw,
        "subscription": {
            "endpoint": endpoint,
            "keys": {
                "p256dh": b64url_encode(ua_pub_raw),
                "auth": b64url_encode(auth_raw),
            },
        },
    }


def _decrypt_rfc8291(body: bytes, ua_priv: ec.EllipticCurvePrivateKey, ua_pub_raw: bytes, auth_raw: bytes) -> bytes:
    salt = body[:16]
    rs = int.from_bytes(body[16:20], "big")
    assert rs == 4096
    idlen = body[20]
    assert idlen == 65
    as_pub_raw = body[21 : 21 + idlen]
    ciphertext = body[21 + idlen :]

    as_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub_raw)
    ecdh_secret = ua_priv.exchange(ec.ECDH(), as_pub)
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_raw,
        info=b"WebPush: info\x00" + ua_pub_raw + as_pub_raw,
    ).derive(ecdh_secret)
    cek = HKDF(algorithm=hashes.SHA256(), length=16, salt=salt, info=b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=salt, info=b"Content-Encoding: nonce\x00").derive(ikm)
    padded = AESGCM(cek).decrypt(nonce, ciphertext, b"")
    assert padded.endswith(b"\x02")
    return padded[:-1]


@pytest.fixture
def push_env(tmp_path, monkeypatch):
    cache_dir = str(tmp_path / "push_cache")
    monkeypatch.setenv("PRAXEON_API_KEY", LOCAL_API_KEY)
    monkeypatch.setenv("PRAXEON_REQUIRE_AUTH", "1")
    service = RuntimeApplicationService(db_dir=cache_dir)
    set_runtime_service(service)
    app = create_app(service=service)
    with TestClient(app) as client:
        yield {"cache_dir": cache_dir, "service": service, "app": app, "client": client}
    set_runtime_service(None)


def _pair_remote(client: TestClient, *, scope: str = "controlar", name: str = "Android Push") -> dict[str, Any]:
    start = client.post(
        "/v1/remote/pair/start",
        json={"scope": scope, "device_name": name, "confirm_total": scope == "total"},
        headers={"X-API-Key": LOCAL_API_KEY},
    )
    assert start.status_code == 201, start.text
    ch = start.json()["data"]
    comp = client.post(
        "/v1/remote/pair/complete",
        json={"pair_id": ch["pair_id"], "pair_secret": ch["pair_secret"], "device_name": name},
    )
    assert comp.status_code == 200, comp.text
    client.cookies.clear()
    return comp.json()["data"]


def test_rfc8291_encryption_and_vapid_signature_roundtrip(tmp_path) -> None:
    db_path = str(tmp_path / "remote_devices.db")
    svc1 = RemoteDeviceService(db_path=db_path)
    priv1, pub1 = svc1.get_vapid_identity()
    svc2 = RemoteDeviceService(db_path=db_path)
    _priv2, pub2 = svc2.get_vapid_identity()
    assert pub1 == pub2
    assert len(b64url_decode(pub1)) == 65

    ua = _generate_ua_subscription()
    msg = json.dumps({"title": "PRAXEON", "body": "Confirmar comando", "url": "/?tab=approvals&session=s-1"}).encode("utf-8")
    encrypted = encrypt_web_push_payload(msg, ua["subscription"]["keys"]["p256dh"], ua["subscription"]["keys"]["auth"])
    decrypted = _decrypt_rfc8291(encrypted, ua["ua_priv"], ua["ua_pub_raw"], ua["auth_raw"])
    assert decrypted == msg

    hdrs = build_vapid_headers(
        endpoint="https://fcm.googleapis.com/fcm/send/abc123",
        private_key=priv1,
        public_b64url=pub1,
        subject="mailto:test@praxeon.local",
    )
    auth_val = hdrs["Authorization"]
    assert auth_val.startswith("vapid t=") and f", k={pub1}" in auth_val
    jwt_part = auth_val.split("vapid t=", 1)[1].split(", k=", 1)[0]
    h_b64, c_b64, s_b64 = jwt_part.split(".")
    claims = json.loads(b64url_decode(c_b64).decode("utf-8"))
    assert claims["aud"] == "https://fcm.googleapis.com"
    assert claims["sub"] == "mailto:test@praxeon.local"
    sig_raw = b64url_decode(s_b64)
    assert len(sig_raw) == 64
    der = encode_dss_signature(int.from_bytes(sig_raw[:32], "big"), int.from_bytes(sig_raw[32:], "big"))
    priv1.public_key().verify(der, f"{h_b64}.{c_b64}".encode("ascii"), ec.ECDSA(hashes.SHA256()))


def test_push_endpoint_ssrf_and_key_validation() -> None:
    for bad in (
        "http://fcm.googleapis.com/fcm/send/1",
        "https://127.0.0.1/push",
        "https://localhost/push",
        "https://10.0.0.5/push",
        "https://169.254.169.254/latest/meta-data",
        "https://user:pass@fcm.googleapis.com/push",
        "https://fcm.googleapis.com/push#frag",
    ):
        with pytest.raises(WebPushValidationError):
            validate_push_endpoint(bad)

    ok_ep = validate_push_endpoint("https://fcm.googleapis.com/fcm/send/ok-id")
    assert ok_ep == "https://fcm.googleapis.com/fcm/send/ok-id"


def test_push_routes_subscribe_test_unsubscribe_and_revocation(push_env) -> None:
    client: TestClient = push_env["client"]
    app = push_env["app"]
    service: RuntimeApplicationService = push_env["service"]
    remote_devices = service.get_remote_device_service()

    ua = _generate_ua_subscription()
    # Local sin contexto remoto no puede suscribirse como dispositivo móvil
    r_local_sub = client.post(
        "/v1/remote/push/subscribe",
        json=ua["subscription"],
        headers={"X-API-Key": LOCAL_API_KEY},
    )
    assert r_local_sub.status_code == 403

    paired = _pair_remote(client, scope="controlar")
    dev_id = paired["device"]["device_id"]
    bearer = {"Authorization": f"Bearer {paired['tokens']['access_token']}"}

    r_key = client.get("/v1/remote/push/vapid-key", headers=bearer)
    assert r_key.status_code == 200
    key_data = r_key.json()["data"]
    assert key_data["enabled"] is True
    assert key_data["subscribed"] is False
    assert len(b64url_decode(key_data["public_key"])) == 65

    # Clave p256dh inválida rechazada con 400
    r_bad = client.post(
        "/v1/remote/push/subscribe",
        json={"endpoint": ua["subscription"]["endpoint"], "keys": {"p256dh": "AAAA", "auth": "BBBB"}},
        headers=bearer,
    )
    assert r_bad.status_code == 400

    # Suscripción válida
    r_sub = client.post("/v1/remote/push/subscribe", json=ua["subscription"], headers=bearer)
    assert r_sub.status_code == 200
    assert r_sub.json()["data"]["subscribed"] is True

    # Lista de dispositivos refleja la suscripción
    devs = client.get("/v1/remote/devices", headers={"X-API-Key": LOCAL_API_KEY}).json()["data"]
    assert devs[0]["push_subscriptions"] == 1

    # Prueba de envío con transporte HTTP simulado
    captured: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append({"url": str(request.url), "headers": dict(request.headers), "body": request.content})
        return httpx.Response(201)

    mock_http = httpx.Client(transport=httpx.MockTransport(_handler))
    app.state.mobile_push_sender = WebPushSender(remote_devices, http_client=mock_http, allow_private_endpoints=True)

    r_test = client.post("/v1/remote/push/test", headers=bearer)
    assert r_test.status_code == 200
    assert r_test.json()["data"]["sent"] == 1
    assert len(captured) == 1
    assert captured[0]["headers"]["content-encoding"] == "aes128gcm"
    plain = json.loads(_decrypt_rfc8291(captured[0]["body"], ua["ua_priv"], ua["ua_pub_raw"], ua["auth_raw"]).decode("utf-8"))
    assert "Notificaciones activas" in plain["title"]

    # Pausa remota bloquea suscripción/test con 503
    client.post("/v1/remote/pause", headers={"X-API-Key": LOCAL_API_KEY})
    assert client.post("/v1/remote/push/test", headers=bearer).status_code == 503
    client.post("/v1/remote/resume", headers={"X-API-Key": LOCAL_API_KEY})

    # Revocación del dispositivo elimina sus suscripciones push
    assert client.delete(f"/v1/remote/devices/{dev_id}", headers={"X-API-Key": LOCAL_API_KEY}).status_code == 200
    assert remote_devices.list_active_push_subscriptions() == []

    # Nuevo dispositivo y logout limpia su suscripción
    paired2 = _pair_remote(client, scope="ver", name="Móvil Logout")
    ua2 = _generate_ua_subscription("https://fcm.googleapis.com/fcm/send/test-sub-2")
    bearer2 = {"Authorization": f"Bearer {paired2['tokens']['access_token']}"}
    assert client.post("/v1/remote/push/subscribe", json=ua2["subscription"], headers=bearer2).status_code == 200
    assert len(remote_devices.list_active_push_subscriptions()) == 1
    assert client.post("/v1/remote/logout", headers=bearer2).status_code == 200
    assert remote_devices.list_active_push_subscriptions() == []


def test_mobile_push_notifier_reacts_to_approvals_and_cleans_410_gone(tmp_path) -> None:
    remote_devices = RemoteDeviceService(db_path=str(tmp_path / "rd.db"))
    ch = remote_devices.start_pairing(scope="controlar")
    paired = remote_devices.complete_pairing(pair_id=ch["pair_id"], pair_secret=ch["pair_secret"], device_name="Pixel")
    dev_id = paired["device"]["device_id"]

    ua = _generate_ua_subscription("https://fcm.googleapis.com/fcm/send/sub-live")
    remote_devices.register_push_subscription(
        dev_id,
        endpoint=ua["subscription"]["endpoint"],
        p256dh=ua["subscription"]["keys"]["p256dh"],
        auth=ua["subscription"]["keys"]["auth"],
    )

    responses = [201, 410]
    sent_bodies: list[bytes] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        sent_bodies.append(request.content)
        code = responses.pop(0) if responses else 201
        return httpx.Response(code)

    sender = WebPushSender(remote_devices, http_client=httpx.Client(transport=httpx.MockTransport(_handler)))
    bus = EventBus()
    notifier = MobilePushNotifier(remote_devices, sender=sender, dedupe_seconds=30.0, async_dispatch=False)
    notifier.attach(bus)

    # 1. Evento approval.requested de decisión con comando sensible (no debe filtrar comando crudo)
    ev1 = make_event(
        event_type=EventType.APPROVAL_REQUESTED,
        session_id="s-abc123",
        sequence=1,
        node_id="act_1",
        decision_id="d_1",
        payload={
            "risk_level": "HIGH",
            "reasons": ["Comando de red"],
            "command": "curl https://secreto.interno/?token=xyz",
        },
    )
    notifier.handle_event(ev1)
    notifier.handle_event(ev1)  # duplicado inmediato ignorado
    assert len(sent_bodies) == 1
    msg1 = json.loads(_decrypt_rfc8291(sent_bodies[0], ua["ua_priv"], ua["ua_pub_raw"], ua["auth_raw"]).decode("utf-8"))
    assert msg1["url"] == "/?tab=approvals&session=s-abc123"
    assert "Comando de red" in msg1["body"]
    assert "secreto.interno" not in json.dumps(msg1)

    # 2. Al completarse la aprobación, permite nuevo aviso si vuelve a pedir confirmación; 410 elimina suscripción
    notifier.handle_event(
        make_event(event_type=EventType.APPROVAL_COMPLETED, session_id="s-abc123", sequence=2, node_id="act_1", decision_id="d_1")
    )
    notifier.handle_event(
        make_event(
            event_type=EventType.APPROVAL_REQUESTED,
            session_id="wfx-s-abc123",
            sequence=3,
            node_id="gate_1",
            payload={"source": "workflow", "execution_id": "wfx-s-abc123", "node_name": "Deploy", "prompt": "Confirmar paso"},
        )
    )
    assert len(sent_bodies) == 2
    msg2 = json.loads(_decrypt_rfc8291(sent_bodies[1], ua["ua_priv"], ua["ua_pub_raw"], ua["auth_raw"]).decode("utf-8"))
    assert msg2["url"] == "/?tab=approvals&session=s-abc123"
    assert "Deploy" in msg2["body"]
    # El 410 Gone eliminó automáticamente la suscripción caducada
    assert remote_devices.list_active_push_subscriptions() == []
    notifier.close()

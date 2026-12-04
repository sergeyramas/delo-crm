"""W4 N4-1 / N4-2c: отправка заказа и квитанция доставки через мост N3-5.

Проверяем: подпись моста обязательна; fail-closed флаги send/driver_docs;
ровно один PDF с точным sha256; классификацию FakeTransport (ok/timeout/refuse);
идемпотентный replay без повторного вызова транспорта и 409 при другом файле;
идемпотентное сохранение серверной и ручной квитанции.

Только синтетические данные: адреса и refs — учебные.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

from app.bridge_send import PreSmtpError

KEY = b"w4-bridge-test-signing-key-0123456789abcdef"
KEY_TEXT = KEY.decode("ascii")
SUB = "test-dispatcher-w4-01"
JTI = "jti-w4-test-0000001"
SEND_PATH = "/s/bridge/send-order"
RECEIPT_PATH = "/s/bridge/receipt"
PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
PDF_SHA = hashlib.sha256(PDF).hexdigest()
OTHER_PDF = PDF + b"% other\n"
OTHER_SHA = hashlib.sha256(OTHER_PDF).hexdigest()


# --- подпись (та же схема, что N3-5) ----------------------------------------


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _session(*, role: str = "dispatcher", sub: str = SUB, key: bytes = KEY) -> str:
    moment = int(time.time())
    payload = {"sub": sub, "role": role, "iat": moment - 5, "exp": moment + 120, "jti": JTI}
    payload_b64 = _b64(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    signature = hmac.new(
        key, b"delo-bridge-session-v1\n" + payload_b64.encode("ascii"), hashlib.sha256
    ).digest()
    return f"v1.{payload_b64}.{_b64(signature)}"


def _request_headers(
    method: str,
    path_with_query: str,
    body: bytes = b"",
    *,
    token: str,
    idempotency_key: str = "",
    key: bytes = KEY,
) -> dict[str, str]:
    ts = int(time.time())
    message = (
        f"delo-bridge-req-v1\n{ts}\n{method}\n{path_with_query}\n"
        f"{idempotency_key}\n{token}\n{hashlib.sha256(body).hexdigest()}"
    )
    signature = hmac.new(key, message.encode("utf-8"), hashlib.sha256).hexdigest()
    headers = {
        "X-Bridge-Session": token,
        "X-Bridge-Timestamp": str(ts),
        "X-Bridge-Signature-256": f"sha256={signature}",
        "Content-Type": "application/json",
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


# --- приложение, транспорт, данные ------------------------------------------


class FakeTransport:
    """Внедряемый MailTransport: ok / timeout / refuse, считает вызовы."""

    def __init__(self, mode: str = "ok") -> None:
        self.mode = mode
        self.calls = 0
        self.sent: list[tuple[object, float]] = []

    def send(self, msg, timeout: float) -> str:
        self.calls += 1
        self.sent.append((msg, timeout))
        if self.mode == "timeout":
            raise TimeoutError("smtp timeout after DATA")
        if self.mode == "refuse":
            raise PreSmtpError("recipient_refused")
        return "<w4-test-message@delo-crm.local>"


def _build(
    env,
    monkeypatch,
    *,
    send: str | None = "1",
    driver_docs: str | None = "0",
    bridge: str | None = "1",
    transport: FakeTransport | None = None,
) -> TestClient:
    values = {
        "DELO_BRIDGE_ENABLED": bridge,
        "DELO_BRIDGE_SIGNING_KEY": KEY_TEXT,
        "DELO_SEND_ENABLED": send,
        "DELO_ATTACH_DRIVER_DOCS": driver_docs,
    }
    for name, value in values.items():
        monkeypatch.delenv(name, raising=False)
        if value is not None:
            monkeypatch.setenv(name, value)
    from app.main import create_app

    client = TestClient(create_app())
    if transport is not None:
        client.app.state.mail_transport = transport
    return client


def _payload(
    *,
    key: str = "send-w4-key-0001",
    blob: bytes = PDF,
    sha: str | None = None,
    **extra,
) -> dict:
    payload = {
        "idempotency_key": key,
        "case_ref": "CASE-W4-001",
        "recipient_ref": "customer@example.test",
        "file_name": "order.pdf",
        "file_sha256": PDF_SHA if sha is None and blob is PDF else hashlib.sha256(blob).hexdigest(),
        "file_b64": base64.b64encode(blob).decode("ascii"),
    }
    if sha is not None:
        payload["file_sha256"] = sha
    payload.update(extra)
    return payload


def _send(
    client: TestClient,
    payload: dict,
    *,
    token: str | None = None,
    signed_key: str | None = None,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
):
    raw = body if body is not None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if headers is None:
        key = payload.get("idempotency_key", "") if signed_key is None else signed_key
        headers = _request_headers(
            "POST", SEND_PATH, raw, token=token or _session(), idempotency_key=key if isinstance(key, str) else ""
        )
    return client.post(SEND_PATH, content=raw, headers=headers)


def _receipt_payload(**overrides) -> dict:
    payload = {
        "case_ref": "CASE-W4-001",
        "sign_id": 14,
        "source": "server",
        "channel": "smtp",
        "max_message_id": "max-msg-0001",
        "sent_at_msk": "2026-12-03T12:00:00+03:00",
        "file_sha256": PDF_SHA,
        "receipt_sha256": hashlib.sha256(b"receipt-server-1").hexdigest(),
    }
    payload.update(overrides)
    return payload


def _receipt(client: TestClient, payload: dict, *, token: str | None = None):
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = _request_headers("POST", RECEIPT_PATH, raw, token=token or _session())
    return client.post(RECEIPT_PATH, content=raw, headers=headers)


def _rows(client: TestClient, table: str) -> list[dict]:
    return client.app.state.db.q(f"SELECT * FROM {table} ORDER BY rowid")


# --- 1. Авторизация моста N3-5 ----------------------------------------------


def test_send_requires_bridge_session(env, monkeypatch):
    transport = FakeTransport()
    client = _build(env, monkeypatch, transport=transport)
    reply = client.post(SEND_PATH, json=_payload())
    assert reply.status_code == 401
    assert reply.json()["error"] == "bridge_session_required"
    assert transport.calls == 0


def test_send_rejects_wrong_signature(env, monkeypatch):
    transport = FakeTransport()
    client = _build(env, monkeypatch, transport=transport)
    payload = _payload()
    raw = json.dumps(payload).encode()
    headers = _request_headers(
        "POST", SEND_PATH, raw, token=_session(key=b"other-w4-key-0123456789abcdef012345"), idempotency_key=payload["idempotency_key"]
    )
    reply = client.post(SEND_PATH, content=raw, headers=headers)
    assert reply.status_code == 401
    assert transport.calls == 0


def test_receipt_requires_bridge_session(env, monkeypatch):
    client = _build(env, monkeypatch)
    reply = client.post(RECEIPT_PATH, json=_receipt_payload())
    assert reply.status_code == 401


def test_bridge_disabled_blocks_send(env, monkeypatch):
    transport = FakeTransport()
    client = _build(env, monkeypatch, bridge=None, transport=transport)
    reply = _send(client, _payload())
    assert reply.status_code == 503
    assert reply.json()["error"] == "bridge_disabled"
    assert transport.calls == 0


# --- 2. Fail-closed флаги ---------------------------------------------------


def test_send_disabled_by_default(env, monkeypatch):
    transport = FakeTransport()
    client = _build(env, monkeypatch, send=None, transport=transport)
    reply = _send(client, _payload())
    assert reply.status_code == 503
    assert reply.json()["error"] == "send_disabled"
    assert transport.calls == 0


@pytest.mark.parametrize("raw", ["0", "true", "yes", "2", " 1 "])
def test_send_flag_only_exact_one(env, monkeypatch, raw):
    transport = FakeTransport()
    client = _build(env, monkeypatch, send=raw, transport=transport)
    reply = _send(client, _payload())
    assert reply.status_code == 503
    assert reply.json()["error"] == "send_disabled"
    assert transport.calls == 0


@pytest.mark.parametrize("raw", ["1", "true", "", " 0 ", "00"])
def test_driver_docs_flag_must_be_exact_zero(env, monkeypatch, raw):
    """Водительские файлы не уходят никогда: только строгое "0" разрешает маршрут."""
    transport = FakeTransport()
    client = _build(env, monkeypatch, driver_docs=raw, transport=transport)
    reply = _send(client, _payload())
    assert reply.status_code == 503
    assert reply.json()["error"] == "driver_docs_forbidden"
    assert transport.calls == 0
    assert _rows(client, "bridge_order_sends") == []


# --- 3. Ровно один PDF и точный sha256 --------------------------------------


def test_one_pdf_is_sent(env, monkeypatch):
    transport = FakeTransport()
    client = _build(env, monkeypatch, transport=transport)
    reply = _send(client, _payload())
    assert reply.status_code == 200
    body = reply.json()
    assert body["ok"] is True
    assert body["status"] == "sent"
    assert body["idempotent_replay"] is False
    assert body["message_id"] == "<w4-test-message@delo-crm.local>"
    assert transport.calls == 1
    msg, timeout = transport.sent[0]
    assert timeout == 30.0
    assert msg["Subject"] == "Заказ CASE-W4-001"
    attachments = list(msg.iter_attachments())
    assert len(attachments) == 1
    assert attachments[0].get_content() == PDF
    row = _rows(client, "bridge_order_sends")[0]
    assert row["status"] == "sent"
    assert row["file_sha256"] == PDF_SHA
    assert row["message_id"] == "<w4-test-message@delo-crm.local>"


def test_sha_mismatch_is_422(env, monkeypatch):
    transport = FakeTransport()
    client = _build(env, monkeypatch, transport=transport)
    reply = _send(client, _payload(sha="0" * 64))
    assert reply.status_code == 422
    assert reply.json()["error"] == "sha_mismatch"
    assert transport.calls == 0


def test_not_pdf_is_422(env, monkeypatch):
    transport = FakeTransport()
    client = _build(env, monkeypatch, transport=transport)
    reply = _send(client, _payload(blob=b"not a pdf at all"))
    assert reply.status_code == 422
    assert reply.json()["error"] == "invalid_pdf"
    assert transport.calls == 0


def test_pdf_over_5_mib_is_422(env, monkeypatch):
    transport = FakeTransport()
    client = _build(env, monkeypatch, transport=transport)
    big = b"%PDF-" + b"0" * (5 * 1024 * 1024)
    reply = _send(client, _payload(blob=big))
    assert reply.status_code == 422
    assert reply.json()["error"] == "invalid_pdf"
    assert transport.calls == 0


@pytest.mark.parametrize("extra", [{"attachments": []}, {"files": []}, {"file": "x"}])
def test_extra_attachment_fields_are_422(env, monkeypatch, extra):
    transport = FakeTransport()
    client = _build(env, monkeypatch, transport=transport)
    reply = _send(client, _payload(**extra))
    assert reply.status_code == 422
    assert reply.json()["error"] == "attachment_count"
    assert transport.calls == 0


def test_file_b64_list_is_attachment_count(env, monkeypatch):
    transport = FakeTransport()
    client = _build(env, monkeypatch, transport=transport)
    reply = _send(client, _payload(file_b64=[base64.b64encode(PDF).decode()]))
    assert reply.status_code == 422
    assert reply.json()["error"] == "attachment_count"
    assert transport.calls == 0


def test_missing_attachment_is_attachment_count(env, monkeypatch):
    transport = FakeTransport()
    client = _build(env, monkeypatch, transport=transport)
    payload = _payload()
    payload.pop("file_b64")
    reply = _send(client, payload)
    assert reply.status_code == 422
    assert reply.json()["error"] == "attachment_count"
    assert transport.calls == 0


def test_broken_base64_is_422(env, monkeypatch):
    transport = FakeTransport()
    client = _build(env, monkeypatch, transport=transport)
    reply = _send(client, _payload(file_b64="!!! not base64 !!!"))
    assert reply.status_code == 422
    assert reply.json()["error"] == "invalid_pdf"
    assert transport.calls == 0


# --- 4. Классификация FakeTransport -----------------------------------------


def test_transport_timeout_is_uncertain(env, monkeypatch):
    transport = FakeTransport("timeout")
    client = _build(env, monkeypatch, transport=transport)
    reply = _send(client, _payload())
    assert reply.status_code == 202
    body = reply.json()
    assert body["ok"] is True
    assert body["status"] == "uncertain"
    assert body["idempotent_replay"] is False
    assert transport.calls == 1
    row = _rows(client, "bridge_order_sends")[0]
    assert row["status"] == "uncertain"


def test_transport_refuse_is_failed_pre_smtp(env, monkeypatch):
    transport = FakeTransport("refuse")
    client = _build(env, monkeypatch, transport=transport)
    reply = _send(client, _payload())
    assert reply.status_code == 502
    body = reply.json()
    assert body["ok"] is False
    assert body["status"] == "failed"
    assert body["stage"] == "pre_smtp"
    assert transport.calls == 1
    row = _rows(client, "bridge_order_sends")[0]
    assert row["status"] == "failed"
    assert row["stage"] == "pre_smtp"


# --- 5. Идемпотентность отправки --------------------------------------------


def test_idempotent_replay_does_not_send_again(env, monkeypatch):
    transport = FakeTransport()
    client = _build(env, monkeypatch, transport=transport)
    payload = _payload()
    first = _send(client, payload)
    second = _send(client, payload)
    assert first.status_code == 200 and first.json()["idempotent_replay"] is False
    assert second.status_code == 200 and second.json()["idempotent_replay"] is True
    assert second.json()["message_id"] == first.json()["message_id"]
    assert transport.calls == 1
    assert len(_rows(client, "bridge_order_sends")) == 1


def test_same_key_other_file_is_409(env, monkeypatch):
    transport = FakeTransport()
    client = _build(env, monkeypatch, transport=transport)
    payload = _payload()
    first = _send(client, payload)
    assert first.status_code == 200
    conflict = _send(client, _payload(blob=OTHER_PDF, sha=OTHER_SHA))
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "idempotency_conflict"
    assert transport.calls == 1


def test_replay_of_failed_does_not_retry(env, monkeypatch):
    transport = FakeTransport("refuse")
    client = _build(env, monkeypatch, transport=transport)
    payload = _payload()
    first = _send(client, payload)
    assert first.status_code == 502
    transport.mode = "ok"
    second = _send(client, payload)
    assert second.status_code == 502
    assert second.json()["idempotent_replay"] is True
    assert transport.calls == 1


def test_replay_of_uncertain_does_not_retry(env, monkeypatch):
    transport = FakeTransport("timeout")
    client = _build(env, monkeypatch, transport=transport)
    payload = _payload()
    first = _send(client, payload)
    assert first.status_code == 202
    transport.mode = "ok"
    second = _send(client, payload)
    assert second.status_code == 202
    assert second.json()["idempotent_replay"] is True
    assert transport.calls == 1


def test_header_key_must_match_body(env, monkeypatch):
    transport = FakeTransport()
    client = _build(env, monkeypatch, transport=transport)
    reply = _send(client, _payload(key="send-w4-key-0001"), signed_key="send-w4-key-0002")
    assert reply.status_code == 422
    assert reply.json()["error"] == "invalid_idempotency_key"
    assert transport.calls == 0


# --- 6. Квитанции доставки --------------------------------------------------


def test_receipt_server_saved_and_idempotent(env, monkeypatch):
    client = _build(env, monkeypatch)
    payload = _receipt_payload()
    first = _receipt(client, payload)
    assert first.status_code == 200
    body = first.json()
    assert body["ok"] is True
    assert body["source"] == "server"
    assert body["channel"] == "smtp"
    assert body["idempotent_replay"] is False
    receipt_id = body["receipt_id"]
    rows = _rows(client, "bridge_delivery_receipts")
    assert len(rows) == 1
    assert rows[0]["sent_at_msk"] == "2026-12-03T12:00:00+03:00"

    second = _receipt(client, payload)
    assert second.status_code == 200
    assert second.json()["idempotent_replay"] is True
    assert second.json()["receipt_id"] == receipt_id
    assert len(_rows(client, "bridge_delivery_receipts")) == 1


def test_manual_receipt_does_not_overwrite_server(env, monkeypatch):
    client = _build(env, monkeypatch)
    server_payload = _receipt_payload()
    server = _receipt(client, server_payload)
    assert server.status_code == 200
    server_id = server.json()["receipt_id"]

    manual_payload = _receipt_payload(
        source="manual_upload",
        channel="max_test",
        receipt_sha256=hashlib.sha256(b"receipt-manual-1").hexdigest(),
    )
    manual = _receipt(client, manual_payload)
    assert manual.status_code == 200
    assert manual.json()["source"] == "manual_upload"
    assert manual.json()["receipt_id"] != server_id

    rows = _rows(client, "bridge_delivery_receipts")
    assert len(rows) == 2
    server_row = next(row for row in rows if row["id"] == server_id)
    assert server_row["source"] == "server"
    assert server_row["receipt_sha256"] == server_payload["receipt_sha256"]
    assert server_row["file_sha256"] == server_payload["file_sha256"]
    manual_row = next(row for row in rows if row["id"] == manual.json()["receipt_id"])
    assert manual_row["source"] == "manual_upload"
    assert manual_row["channel"] == "max_test"

    replay = _receipt(client, manual_payload)
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    assert len(_rows(client, "bridge_delivery_receipts")) == 2


def test_second_server_receipt_is_409(env, monkeypatch):
    client = _build(env, monkeypatch)
    assert _receipt(client, _receipt_payload()).status_code == 200
    conflict = _receipt(
        client,
        _receipt_payload(receipt_sha256=hashlib.sha256(b"receipt-server-2").hexdigest()),
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "receipt_conflict"
    assert len(_rows(client, "bridge_delivery_receipts")) == 1


@pytest.mark.parametrize(
    "override",
    [
        {"source": "email"},
        {"channel": "sms"},
        {"sign_id": 0},
        {"sign_id": True},
        {"file_sha256": "not-hex"},
        {"receipt_sha256": "ABC"},
        {"sent_at_msk": "2026-12-03 12:00:00"},
    ],
)
def test_receipt_validation(env, monkeypatch, override):
    client = _build(env, monkeypatch)
    reply = _receipt(client, _receipt_payload(**override))
    assert reply.status_code == 422
    assert _rows(client, "bridge_delivery_receipts") == []

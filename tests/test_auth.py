"""X-Api-Key check: which routes need it, which stay open, and when it is off."""

import asyncio

import pytest

from auth import ApiKeyMiddleware

SINCE = "2026-12-04T00:00:00Z"

# (method, path, json body) for every route that must need the key.
PROTECTED = [
    ("POST", "/test/print", {"intent_type": "generic", "content": "hello"}),
    ("POST", "/test/photo", None),
    ("POST", "/sms/send", {"recipient": "+15550100", "message": "hi", "via": "tests"}),
    ("GET", f"/sms/inbox?since={SINCE}", None),
    ("POST", "/call/open", {"session_id": "s1", "content": "caller"}),
    ("POST", "/call/append", {"session_id": "s1", "content": "more"}),
    ("POST", "/call/close", {"session_id": "s1"}),
    ("GET", "/call/status", None),
    ("POST", "/queue/retry", None),
    ("GET", "/queue/status", None),
    ("GET", "/openapi.json", None),
    ("GET", "/docs", None),
    ("POST", "/webhook/textbee", {"phone": "+15550100", "message": "hi"}),
    ("GET", "/no-such-route", None),
]
PROTECTED_IDS = [f"{method} {path.split('?')[0]}" for method, path, _ in PROTECTED]


def _nothing_ran(stubs):
    return all(not stub.calls for stub in stubs.values())


@pytest.mark.parametrize("method,path,body", PROTECTED, ids=PROTECTED_IDS)
def test_key_missing_is_rejected(client, stubs, api_key, method, path, body):
    response = client.request(method, path, json=body)
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid or missing API key"}
    assert _nothing_ran(stubs)


@pytest.mark.parametrize("method,path,body", PROTECTED, ids=PROTECTED_IDS)
def test_key_wrong_is_rejected(client, stubs, api_key, method, path, body):
    response = client.request(method, path, json=body, headers={"X-Api-Key": "wrong-key"})
    assert response.status_code == 401
    assert _nothing_ran(stubs)


@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "test-key-012345678",        # one character short
        "test-key-0123456789x",      # one character long
        "TEST-KEY-0123456789",       # case matters
    ],
)
def test_near_miss_keys_are_rejected(client, api_key, bad_key):
    response = client.get("/call/status", headers={"X-Api-Key": bad_key})
    assert response.status_code == 401


def test_non_ascii_key_is_rejected_not_crashed(client, api_key):
    response = client.get("/call/status", headers={"X-Api-Key": b"\xff\xfekey"})
    assert response.status_code == 401


def test_key_in_query_string_or_bearer_does_not_count(client, api_key):
    assert client.get(f"/call/status?key={api_key}&x-api-key={api_key}").status_code == 401
    assert (
        client.get("/call/status", headers={"Authorization": f"Bearer {api_key}"}).status_code
        == 401
    )


def test_forwarded_for_header_cannot_claim_loopback(client, api_key):
    response = client.get("/call/status", headers={"X-Forwarded-For": "127.0.0.1"})
    assert response.status_code == 401


def test_key_right_test_print(client, stubs, api_key):
    response = client.post(
        "/test/print",
        json={"intent_type": "generic", "content": "hello", "via": "megamind", "sender": "megamind"},
        headers={"X-Api-Key": api_key},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "sent_to_printer"
    (job,), _ = stubs["print_job"].calls[0]
    assert job["content"] == "hello"
    assert job["via"] == "megamind"


def test_key_right_sms_send(client, stubs, api_key):
    response = client.post(
        "/sms/send",
        json={"recipient": "+15550100", "message": "hi", "via": "survivor"},
        headers={"X-Api-Key": api_key},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "sent", "recipient": "+15550100"}
    assert stubs["sms_send"].calls == [(("+15550100", "hi"), {})]
    assert "via survivor" in stubs["telegram_send"].calls[0][0][0]


def test_key_right_other_routes(client, stubs, api_key):
    headers = {"X-Api-Key": api_key}
    assert client.post("/test/photo", headers=headers).status_code == 200
    assert client.post("/queue/retry", headers=headers).json() == {"status": "retry_started"}
    assert client.get("/queue/status", headers=headers).status_code == 200
    assert client.get("/call/status", headers=headers).json()["open"] is False
    assert (
        client.post(
            "/call/open", json={"session_id": "s1", "content": "caller"}, headers=headers
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/call/append", json={"session_id": "s1", "content": "more"}, headers=headers
        ).status_code
        == 200
    )
    assert client.post("/call/close", json={"session_id": "s1"}, headers=headers).status_code == 200
    assert len(stubs["call_open"].calls) == 1
    assert len(stubs["process_queue"].calls) == 1
    assert len(stubs["print_job"].calls) == 1


def test_header_name_is_case_insensitive_and_value_is_trimmed(client, api_key):
    assert client.get("/call/status", headers={"x-api-key": f" {api_key} "}).status_code == 200


def test_key_in_env_is_trimmed(client, monkeypatch):
    monkeypatch.setenv("PRINTBOT_API_KEY", "  padded-key \n")
    assert client.get("/call/status", headers={"X-Api-Key": "padded-key"}).status_code == 200
    assert client.get("/call/status").status_code == 401


def test_health_stays_open(client, api_key):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_sms_gate_webhook_stays_open(client, stubs, api_key):
    payload = {
        "event": "sms:received",
        "payload": {
            "sender": "+15550111",
            "message": "open route check",
            "receivedAt": "2026-12-04T09:00:00.000-06:00",
        },
    }
    response = client.post("/webhook/sms-gate", json=payload)
    assert response.status_code == 200
    assert response.json()["status"] == "accepted"
    # The text really went on to the print and Telegram paths.
    assert stubs["process_message"].calls[0][1]["message"] == "open route check"
    assert stubs["telegram_forward_sms"].calls[0][1]["sender_phone"] == "+15550111"


def test_sms_gate_webhook_still_checks_its_own_signature(client, stubs, api_key, monkeypatch):
    monkeypatch.setenv("SMSGATE_SIGNING_KEY", "signing-key")
    response = client.post(
        "/webhook/sms-gate",
        json={"event": "sms:received", "payload": {"sender": "+15550111", "message": "forged"}},
        headers={"X-Signature": "00", "X-Timestamp": "1"},
    )
    assert response.json()["status"] == "unauthorized"
    assert _nothing_ran(stubs)


def test_open_paths_are_exact(client, api_key):
    assert client.get("/health/x").status_code == 401
    assert client.post("/webhook/sms-gate/extra", json={}).status_code == 401
    assert client.post("/webhook/other", json={}).status_code == 401


def test_textbee_route_is_gone(client, api_key):
    response = client.post(
        "/webhook/textbee",
        json={"phone": "+15550100", "message": "hi"},
        headers={"X-Api-Key": api_key},
    )
    assert response.status_code == 404


def test_check_is_off_when_key_is_empty(client, stubs, monkeypatch):
    for value in ("", "   "):
        monkeypatch.setenv("PRINTBOT_API_KEY", value)
        assert client.get("/call/status").status_code == 200
        assert client.post("/queue/retry").status_code == 200
    monkeypatch.delenv("PRINTBOT_API_KEY")
    assert client.get("/call/status").status_code == 200


# --- the middleware on its own: where the request comes from -----------------


def _run_middleware(client_addr, headers=(), path="/test/print"):
    """Send one request through ApiKeyMiddleware. Returns (reached_app, status)."""
    reached = []
    sent = []

    async def inner(scope, receive, send):
        reached.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "headers": list(headers),
        "client": client_addr,
    }
    asyncio.run(ApiKeyMiddleware(inner)(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return bool(reached), status


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_loopback_caller_needs_no_key(api_key, host):
    assert _run_middleware((host, 50000)) == (True, 200)


@pytest.mark.parametrize("client_addr", [("172.19.0.1", 50000), ("192.168.68.20", 50000), None])
def test_any_other_caller_needs_the_key(api_key, client_addr):
    assert _run_middleware(client_addr) == (False, 401)
    assert _run_middleware(client_addr, [(b"x-api-key", api_key.encode())]) == (True, 200)


def test_non_http_scopes_pass_through(api_key):
    reached = []

    async def inner(scope, receive, send):
        reached.append(scope["type"])

    asyncio.run(ApiKeyMiddleware(inner)({"type": "lifespan"}, None, None))
    assert reached == ["lifespan"]

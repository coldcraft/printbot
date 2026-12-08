"""SMSGateOutbound.send: short codes skip the gateway's phone-number check, numbers keep it."""

import asyncio
import json

import httpx
import pytest

from smsgate_outbound import SMSGateOutbound, is_short_code


def gateway(status=202):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json={"id": "abc", "state": "Pending"})

    out = SMSGateOutbound()
    out.base_url = "http://phone.test:8080"
    out.username = "sms"
    out.password = "phone-password"
    out.enabled = True
    out.transport = httpx.MockTransport(handler)
    return out, seen


@pytest.mark.parametrize("recipient", ["75137", "69877", "1234", " 75137 "])
def test_short_code_skips_phone_validation(recipient):
    out, seen = gateway()
    assert asyncio.run(out.send(recipient, "YES")) is True
    (request,) = seen
    assert request.url.path == "/messages"
    assert request.url.params.get("skipPhoneValidation") == "true"
    assert json.loads(request.content) == {"message": "YES", "phoneNumbers": [recipient]}


@pytest.mark.parametrize("recipient", ["+13125550123", "3125550123", "+13125550199"])
def test_phone_number_keeps_validation(recipient):
    out, seen = gateway()
    assert asyncio.run(out.send(recipient, "hi")) is True
    (request,) = seen
    assert "skipPhoneValidation" not in request.url.params


def test_gateway_error_is_false():
    out, _ = gateway(status=400)
    assert asyncio.run(out.send("75137", "YES")) is False


@pytest.mark.parametrize(
    "value, expected",
    [
        ("75137", True),
        ("123", True),
        ("12345678", True),
        ("12", False),
        ("123456789", False),
        ("3125550123", False),
        ("+75137", False),
        ("UPS", False),
        ("", False),
        (None, False),
    ],
)
def test_is_short_code(value, expected):
    assert is_short_code(value) is expected

"""GET /sms/inbox: the since filter, UTC conversion, ordering, paging, failures."""

from datetime import datetime, timezone
from urllib.parse import quote

import httpx
import pytest

import main
from smsgate_outbound import format_utc, parse_gateway_time


def row(created_at, sender="+15550111", kind="SMS", text="hello", **extra):
    return {
        "id": extra.pop("id", created_at),
        "type": kind,
        "sender": sender,
        "recipient": None,
        "simNumber": 1,
        "contentPreview": text,
        "createdAt": created_at,
        **extra,
    }


class FakePhone:
    """Stands in for the phone's /inbox. Newest first, like the real one."""

    def __init__(self, rows, honor_from=True, page_cap=200, status=200, total_header=True, now=None):
        self.rows = rows
        self.now = now          # like the real phone: 400 when `from` is later than its clock
        self.honor_from = honor_from
        self.page_cap = page_cap
        self.status = status
        self.total_header = total_header
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.path == "/inbox"
        assert request.headers["authorization"].startswith("Basic ")
        if self.status != 200:
            return httpx.Response(self.status, json={"message": "nope"})

        params = request.url.params
        if self.now and "from" in params and parse_gateway_time(params["from"]) > self.now:
            return httpx.Response(400, json={"message": "from is after to"})
        data = sorted(
            self.rows,
            key=lambda r: parse_gateway_time(r["createdAt"]) or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        if self.honor_from and "from" in params:
            start = parse_gateway_time(params["from"])
            data = [r for r in data if (parse_gateway_time(r["createdAt"]) or start) >= start]
        offset = int(params.get("offset", 0))
        limit = min(int(params.get("limit", 50)), self.page_cap)
        headers = {"X-Total-Count": str(len(data))} if self.total_header else {}
        return httpx.Response(200, json=data[offset : offset + limit], headers=headers)


@pytest.fixture
def phone(monkeypatch, api_key):
    def install(rows, **kwargs):
        fake = FakePhone(rows, **kwargs)
        monkeypatch.setattr(main.smsgate, "base_url", "http://phone.test:8080")
        monkeypatch.setattr(main.smsgate, "username", "sms")
        monkeypatch.setattr(main.smsgate, "password", "phone-password")
        monkeypatch.setattr(main.smsgate, "enabled", True)
        monkeypatch.setattr(main.smsgate, "transport", httpx.MockTransport(fake))
        return fake

    return install


def get_inbox(client, api_key, since, **params):
    query = "&".join([f"since={quote(since, safe='')}"] + [f"{k}={v}" for k, v in params.items()])
    return client.get(f"/sms/inbox?{query}", headers={"X-Api-Key": api_key})


# Three texts on a CST morning: 14:59:59Z, 15:00:00Z and 15:02:36Z.
MORNING = [
    row("2026-12-04T08:59:59.000-06:00", text="before"),
    row("2026-12-04T09:00:00.000-06:00", text="at the boundary"),
    row("2026-12-04T09:02:36.000-06:00", text="after"),
]


def test_since_filter_keeps_at_or_after_newest_first(client, api_key, phone):
    phone(MORNING)
    response = get_inbox(client, api_key, "2026-12-04T15:00:00Z")
    assert response.status_code == 200
    assert response.json() == {
        "messages": [
            {
                "sender": "+15550111",
                "received": "2026-12-04T15:02:36.000Z",
                "type": "SMS",
                "text": "after",
            },
            {
                "sender": "+15550111",
                "received": "2026-12-04T15:00:00.000Z",
                "type": "SMS",
                "text": "at the boundary",
            },
        ]
    }


@pytest.mark.parametrize("honor_from", [True, False], ids=["phone-filters", "phone-ignores-from"])
def test_since_filter_does_not_depend_on_the_phone(client, api_key, phone, honor_from):
    fake = phone(MORNING, honor_from=honor_from)
    texts = [m["text"] for m in get_inbox(client, api_key, "2026-12-04T15:00:01Z").json()["messages"]]
    assert texts == ["after"]
    # The phone is asked for a window that starts no later than `since`.
    asked = parse_gateway_time(fake.requests[0].url.params["from"])
    assert asked <= datetime(2026, 12, 4, 15, 0, 1, tzinfo=timezone.utc)


def test_since_after_everything_returns_empty_list(client, api_key, phone):
    phone(MORNING)
    assert get_inbox(client, api_key, "2026-12-05T00:00:00Z").json() == {"messages": []}


def test_since_in_the_future_returns_empty_list_not_an_error(client, api_key, phone):
    # Seen on the real phone: a `from` later than its clock gets a 400.
    fake = phone(MORNING, now=datetime(2026, 12, 4, 16, 0, tzinfo=timezone.utc))
    response = get_inbox(client, api_key, "2030-01-01T00:00:00Z")
    assert response.status_code == 200
    assert response.json() == {"messages": []}
    assert [r.url.params.get("from") is not None for r in fake.requests] == [True, False]


def test_phone_clock_behind_ours_loses_nothing(client, api_key, phone):
    # `since` is in the phone's future but a message at that instant exists.
    fake = phone(MORNING, now=datetime(2026, 12, 4, 15, 2, 0, tzinfo=timezone.utc))
    response = get_inbox(client, api_key, "2026-12-04T15:02:36Z")
    assert [m["text"] for m in response.json()["messages"]] == ["after"]
    assert len(fake.requests) == 2


def test_phone_400_without_a_from_filter_is_still_an_error(client, api_key, phone):
    phone(MORNING, status=400)
    assert get_inbox(client, api_key, "2026-12-04T00:00:00Z").status_code == 502


def test_received_is_converted_to_utc(client, api_key, phone):
    phone(
        [
            row("2026-12-04T09:02:36.000-06:00", text="cst"),           # winter, UTC-6
            row("2026-07-11T21:38:06.000-05:00", text="cdt"),           # summer, UTC-5: next day in UTC
            row("2026-12-04T23:30:00.250+05:30", text="other zone"),
            row("2026-12-01T12:00:00Z", text="already utc"),
            row("2026-12-02T12:00:00", text="no offset is read as utc"),
        ]
    )
    messages = get_inbox(client, api_key, "2026-01-01T00:00:00Z").json()["messages"]
    assert {m["text"]: m["received"] for m in messages} == {
        "cst": "2026-12-04T15:02:36.000Z",
        "cdt": "2026-07-12T02:38:06.000Z",
        "other zone": "2026-12-04T18:00:00.250Z",
        "already utc": "2026-12-01T12:00:00.000Z",
        "no offset is read as utc": "2026-12-02T12:00:00.000Z",
    }
    # Sorted by the real instant, not by the local-time string.
    assert [m["text"] for m in messages] == [
        "other zone",
        "cst",
        "no offset is read as utc",
        "already utc",
        "cdt",
    ]


@pytest.mark.parametrize(
    "since",
    [
        "2026-12-04T15:00:00Z",
        "2026-12-04T15:00:00+00:00",
        "2026-12-04T09:00:00-06:00",       # same instant, given in Central time
        "2026-12-04T09:00:00.000-06:00",
        "2026-12-04T15:00:00",             # no offset is read as UTC
        "2026-12-04 15:00:00",
    ],
)
def test_since_accepts_any_offset(client, api_key, phone, since):
    phone(MORNING)
    texts = [m["text"] for m in get_inbox(client, api_key, since).json()["messages"]]
    assert texts == ["after", "at the boundary"]


def test_since_with_unencoded_plus_still_parses(client, api_key, phone):
    # "+" in a raw query string reaches the server as a space.
    phone(MORNING)
    response = client.get(
        "/sms/inbox?since=2026-12-04T15:00:00+00:00", headers={"X-Api-Key": api_key}
    )
    assert response.status_code == 200
    assert [m["text"] for m in response.json()["messages"]] == ["after", "at the boundary"]


def test_since_is_required(client, api_key, phone):
    fake = phone(MORNING)
    response = client.get("/sms/inbox", headers={"X-Api-Key": api_key})
    assert response.status_code == 422
    assert fake.requests == []


@pytest.mark.parametrize("since", ["yesterday", "", "2026-13-40T00:00:00Z", "1764860400"])
def test_since_that_is_not_a_time_is_rejected(client, api_key, phone, since):
    fake = phone(MORNING)
    response = get_inbox(client, api_key, since)
    assert response.status_code == 400
    assert "ISO-8601" in response.json()["detail"]
    assert fake.requests == []


def test_limit_keeps_the_newest(client, api_key, phone):
    phone(MORNING)
    messages = get_inbox(client, api_key, "2026-12-04T00:00:00Z", limit=2).json()["messages"]
    assert [m["text"] for m in messages] == ["after", "at the boundary"]


@pytest.mark.parametrize("limit", [0, -1, 1001, "abc"])
def test_limit_out_of_range_is_rejected(client, api_key, phone, limit):
    phone(MORNING)
    assert get_inbox(client, api_key, "2026-12-04T00:00:00Z", limit=limit).status_code == 422


def test_item_shape_and_type_passthrough(client, api_key, phone):
    phone(
        [
            row("2026-12-04T09:00:00.000-06:00", kind="MMS_DOWNLOADED", text="photo caption", sender="+15550122"),
            row("2026-12-04T08:00:00.000-06:00", kind="MMS", text=None, sender=None),
        ]
    )
    messages = get_inbox(client, api_key, "2026-12-04T00:00:00Z").json()["messages"]
    assert all(set(m) == {"sender", "received", "type", "text"} for m in messages)
    assert messages[0] == {
        "sender": "+15550122",
        "received": "2026-12-04T15:00:00.000Z",
        "type": "MMS_DOWNLOADED",
        "text": "photo caption",
    }
    assert messages[1]["type"] == "MMS"
    assert messages[1]["text"] == "" and messages[1]["sender"] == ""


def test_rows_without_a_usable_time_are_skipped(client, api_key, phone):
    phone(
        [row("2026-12-04T09:00:00.000-06:00", text="good")]
        + [row("not a time", text="bad"), row(None, text="none")],
        honor_from=False,
    )
    messages = get_inbox(client, api_key, "2026-12-04T00:00:00Z").json()["messages"]
    assert [m["text"] for m in messages] == ["good"]


@pytest.mark.parametrize(
    "page_cap,total_header",
    [(200, True), (200, False), (50, True), (50, False)],
    ids=["200/page", "200/page no total header", "phone caps at 50", "caps at 50 no total header"],
)
def test_reads_every_page(client, api_key, phone, page_cap, total_header):
    rows = [
        row(f"2026-12-{day:02d}T{hour:02d}:{minute:02d}:00.000-06:00", text=f"{day}-{hour}-{minute}")
        for day in (1, 2, 3)
        for hour in range(6)
        for minute in range(0, 60, 2)
    ]
    assert len(rows) == 540
    fake = phone(rows, page_cap=page_cap, total_header=total_header)
    messages = get_inbox(client, api_key, "2026-12-01T00:00:00Z", limit=1000).json()["messages"]
    assert len(messages) == 540
    assert len({m["text"] for m in messages}) == 540
    received = [m["received"] for m in messages]
    assert received == sorted(received, reverse=True)
    offsets = [int(r.url.params["offset"]) for r in fake.requests]
    assert offsets[:3] == [0, page_cap, page_cap * 2]


def test_phone_login_is_sent_to_the_phone_only(client, api_key, phone):
    fake = phone(MORNING)
    response = get_inbox(client, api_key, "2026-12-04T00:00:00Z")
    assert str(fake.requests[0].url).startswith("http://phone.test:8080/inbox?")
    assert "x-api-key" not in fake.requests[0].headers
    assert "phone-password" not in response.text


def test_phone_unreachable_is_502(client, api_key, phone, monkeypatch):
    phone(MORNING)

    def refuse(request):
        raise httpx.ConnectError("connection refused to http://sms:phone-password@phone.test")

    monkeypatch.setattr(main.smsgate, "transport", httpx.MockTransport(refuse))
    response = get_inbox(client, api_key, "2026-12-04T00:00:00Z")
    assert response.status_code == 502
    assert response.json() == {"detail": "phone /inbox unreachable: ConnectError"}


@pytest.mark.parametrize("status", [401, 500])
def test_phone_error_status_is_502(client, api_key, phone, status):
    phone(MORNING, status=status)
    response = get_inbox(client, api_key, "2026-12-04T00:00:00Z")
    assert response.status_code == 502
    assert response.json() == {"detail": f"phone /inbox returned {status}"}


def test_phone_answer_that_is_not_a_list_is_502(client, api_key, phone, monkeypatch):
    phone(MORNING)
    monkeypatch.setattr(
        main.smsgate,
        "transport",
        httpx.MockTransport(lambda request: httpx.Response(200, json={"error": "x"})),
    )
    assert get_inbox(client, api_key, "2026-12-04T00:00:00Z").status_code == 502


def test_gateway_not_configured_is_502(client, api_key):
    # conftest leaves SMSGATE_* empty, so the client is disabled.
    assert main.smsgate.enabled is False
    response = get_inbox(client, api_key, "2026-12-04T00:00:00Z")
    assert response.status_code == 502
    assert response.json() == {"detail": "SMS Gateway is not configured"}


def test_inbox_needs_the_key(client, api_key, phone):
    fake = phone(MORNING)
    assert client.get("/sms/inbox?since=2026-12-04T00:00:00Z").status_code == 401
    assert (
        client.get(
            "/sms/inbox?since=2026-12-04T00:00:00Z", headers={"X-Api-Key": "wrong"}
        ).status_code
        == 401
    )
    assert fake.requests == []


def test_time_helpers():
    assert parse_gateway_time("2026-12-04T09:02:36.000-06:00") == datetime(
        2026, 12, 4, 15, 2, 36, tzinfo=timezone.utc
    )
    assert parse_gateway_time("") is None and parse_gateway_time(12345) is None
    assert format_utc(datetime(2026, 12, 4, 15, 2, 36, 5000, tzinfo=timezone.utc)) == (
        "2026-12-04T15:02:36.005Z"
    )
    assert main._parse_since("2026-12-04T09:00:00-06:00") == datetime(
        2026, 12, 4, 15, 0, tzinfo=timezone.utc
    )

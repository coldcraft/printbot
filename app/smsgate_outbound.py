"""
SMS Gateway client (capcom6 android-sms-gateway, local-server mode).
Sends SMS through the burner phone and reads the phone's inbox.
"""

import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx

from logger import setup_logger

logger = setup_logger(__name__)

INBOX_PAGE_SIZE = 200
INBOX_MAX_PAGES = 50


class SMSGateError(Exception):
    """The phone did not give a usable answer."""


def parse_gateway_time(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 time from the gateway into an aware UTC datetime.

    The phone reports local time with an offset ("2026-12-04T09:02:36.000-06:00").
    A value with no offset is read as UTC. Returns None when it will not parse.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def is_short_code(recipient: Optional[str]) -> bool:
    """A short code (3-8 bare digits, e.g. UPS alerts' 75137), not a phone number.

    The gateway's phone-number check rejects these. It accepts the request (202) and
    then fails the message with "sendSMS: Invalid phone number" unless it is told
    to skip that check.
    """
    return bool(re.fullmatch(r"\d{3,8}", (recipient or "").strip()))


def format_utc(moment: datetime) -> str:
    """UTC ISO-8601 with milliseconds and a Z suffix."""
    return (
        moment.astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


class SMSGateOutbound:
    def __init__(self):
        self.base_url = os.getenv("SMSGATE_BASE_URL", "").strip().rstrip("/")
        self.username = os.getenv("SMSGATE_USERNAME", "").strip()
        self.password = os.getenv("SMSGATE_PASSWORD", "").strip()
        self.timeout = int(os.getenv("SMSGATE_TIMEOUT_SECONDS", 15))
        self.enabled = bool(self.base_url and self.username and self.password)
        # Tests swap in an httpx.MockTransport here; None means the real network.
        self.transport: Optional[httpx.AsyncBaseTransport] = None
        if self.enabled:
            logger.info(f"SMS Gateway outbound ready ({self.base_url})")
        else:
            logger.info(
                "SMS Gateway outbound disabled (SMSGATE_BASE_URL/USERNAME/PASSWORD not set)"
            )

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=self.timeout, transport=self.transport)

    async def send(self, recipient: str, message: str) -> bool:
        if not self.enabled:
            logger.warning("SMS Gateway outbound disabled; cannot send SMS")
            return False

        url = f"{self.base_url}/messages"
        payload = {"message": message, "phoneNumbers": [recipient]}
        params = {"skipPhoneValidation": "true"} if is_short_code(recipient) else None
        try:
            async with self._client() as client:
                resp = await client.post(
                    url,
                    auth=(self.username, self.password),
                    headers={"Content-Type": "application/json"},
                    params=params,
                    json=payload,
                )
        except Exception as e:
            logger.error(f"SMS Gateway outbound HTTP error: {e}")
            return False

        if 200 <= resp.status_code < 300:
            logger.info(
                f"SMS Gateway SMS sent: recipient={recipient} chars={len(message)}"
            )
            return True

        body_preview = (resp.text or "")[:300]
        logger.warning(
            f"SMS Gateway SMS failed: status={resp.status_code} body={body_preview!r}"
        )
        return False

    async def inbox(self, since: datetime, limit: int) -> List[Dict[str, str]]:
        """Messages the phone received at or after `since`, newest first.

        Each item is {"sender", "received", "type", "text"} with `received` in UTC.
        Raises SMSGateError when the phone cannot be read.
        """
        if not self.enabled:
            raise SMSGateError("SMS Gateway is not configured")
        since = since.astimezone(timezone.utc)

        # The phone filters on `from` itself, which keeps the pages small as the
        # inbox grows. Ask one second early and filter again below, so the result
        # does not depend on whether the phone's bound is inclusive, or on an
        # older app version that ignores the parameter.
        params: Dict[str, Any] = {
            "from": (since - timedelta(seconds=1)).isoformat(timespec="milliseconds"),
            "limit": INBOX_PAGE_SIZE,
        }

        rows: List[Dict[str, Any]] = []
        try:
            async with self._client() as client:
                for _ in range(INBOX_MAX_PAGES):
                    resp = await client.get(
                        f"{self.base_url}/inbox",
                        auth=(self.username, self.password),
                        params={**params, "offset": len(rows)},
                    )
                    if resp.status_code == 400 and "from" in params:
                        # The phone refuses a window it does not like (a `from`
                        # later than its own clock, for one). Read everything
                        # and let the filter below decide.
                        del params["from"]
                        rows = []
                        continue
                    if resp.status_code != 200:
                        raise SMSGateError(f"phone /inbox returned {resp.status_code}")
                    page = resp.json()
                    if not isinstance(page, list):
                        raise SMSGateError("phone /inbox did not return a list")
                    if not page:
                        break
                    rows.extend(page)
                    total = resp.headers.get("x-total-count", "")
                    if total.isdigit() and len(rows) >= int(total):
                        break
        except SMSGateError:
            raise
        except Exception as e:
            raise SMSGateError(f"phone /inbox unreachable: {type(e).__name__}") from e

        messages = []
        skipped = 0
        for row in rows:
            if not isinstance(row, dict):
                skipped += 1
                continue
            received = parse_gateway_time(row.get("createdAt"))
            if received is None:
                skipped += 1
                continue
            if received < since:
                continue
            messages.append((received, row))
        if skipped:
            logger.warning(f"SMS Gateway inbox: skipped {skipped} rows with no usable createdAt")

        messages.sort(key=lambda item: item[0], reverse=True)
        return [
            {
                "sender": str(row.get("sender") or ""),
                "received": format_utc(received),
                "type": str(row.get("type") or ""),
                "text": str(row.get("contentPreview") or ""),
            }
            for received, row in messages[:limit]
        ]

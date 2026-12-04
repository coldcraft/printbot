"""
PrintBot — Main FastAPI application
Receives SMS webhooks, orchestrates Ollama parsing, prints receipts.
"""

import os
import re
import hmac
import base64
import hashlib
from fastapi import FastAPI, HTTPException, BackgroundTasks, Query, Request
from pydantic import BaseModel
from datetime import datetime, timezone
import logging
import json
from typing import Any, Dict, Optional
from dotenv import load_dotenv

from logger import setup_logger
from auth import ApiKeyMiddleware, configured_key
from router import Router
from call_session import CallSessionManager, CallSessionBusy, CallSessionUnknown
from job_queue import JobQueue
from telegram_bridge import TelegramBridge, _escape_html
from smsgate_outbound import SMSGateOutbound, SMSGateError

APP_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(APP_DIR)
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

# Setup logging
logger = setup_logger(__name__)

app = FastAPI(title="PrintBot", version="0.1.0")
# Every route except /health and /webhook/sms-gate needs X-Api-Key (see auth.py).
app.add_middleware(ApiKeyMiddleware)

# Initialize components
router = Router()
job_queue = JobQueue()
router.set_job_queue(job_queue)
call_sessions = CallSessionManager(router)
telegram = TelegramBridge()
smsgate = SMSGateOutbound()
# Telegram replies go out as SMS through the burner phone.
telegram.set_sms_sender(smsgate.send)

class InboundSms(BaseModel):
    """One inbound text, normalized from the gateway webhook."""
    phone: str
    message: str
    timestamp: Optional[str] = None
    bypass_rate_limit: bool = False


def _first_non_empty(payload: Dict[str, Any], keys: list[str]) -> Optional[str]:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)):
            return str(value)
    return None


def _normalize_e164_us(phone: Optional[str]) -> str:
    """Coerce a phone number to E.164. Defaults to US country code for 10-digit input."""
    if not phone:
        return ""
    raw = str(phone).strip()
    if raw.startswith("+"):
        return raw
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return f"+{digits}" if digits else raw


def _truncate_for_log(obj: Any, max_str: int = 200) -> Any:
    """Recursively replace long strings with a length+prefix summary so logs stay readable."""
    if isinstance(obj, dict):
        return {k: _truncate_for_log(v, max_str) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_truncate_for_log(v, max_str) for v in obj]
    if isinstance(obj, str) and len(obj) > max_str:
        return f"<str len={len(obj)} prefix={obj[:60]!r}>"
    return obj


def _normalize_smsgate_payload(
    payload: Dict[str, Any],
) -> tuple[Optional[InboundSms], str]:
    """
    Normalize a capcom6 SMS Gateway webhook into our common record shape.
    Returns (record, event_type). Record is None for unsupported events
    (e.g. mms:received, system:ping) or malformed payloads — caller decides.
    """
    event_type = str(payload.get("event") or "").strip()
    inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}

    if event_type != "sms:received":
        return None, event_type

    merged = {**payload, **inner}
    phone = _first_non_empty(merged, ["sender", "from", "phone"])
    message = _first_non_empty(merged, ["message", "text", "body"])
    timestamp = _first_non_empty(merged, ["receivedAt", "timestamp"])
    if not phone or not message:
        return None, event_type

    return (
        InboundSms(
            phone=phone,
            message=message,
            timestamp=timestamp,
            bypass_rate_limit=False,
        ),
        event_type,
    )


def _verify_smsgate_signature(
    raw_body: bytes,
    timestamp: str,
    signature: str,
    signing_key: str,
) -> bool:
    """
    Verify capcom6 SMS Gateway webhook signature.
    Per docs: HMAC-SHA256(key, raw_body || X-Timestamp), hex digest, constant-time compare.
    """
    if not signature or not timestamp:
        return False
    payload = raw_body + timestamp.encode("utf-8")
    expected = hmac.new(
        signing_key.encode("utf-8"), payload, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature.strip())


def _parse_since(value: str) -> Optional[datetime]:
    """Parse the `since` query value into an aware UTC datetime, or None.

    A value with no offset is read as UTC. An unencoded "+" in a query string
    arrives as a space ("...T00:00:00 00:00"), so that one is put back.
    """
    text = (value or "").strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(re.sub(r" (\d{2}:?\d{2})$", r"+\1", text))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class TestPrintRequest(BaseModel):
    """Manual test print endpoint"""
    intent_type: str  # "reminder", "url", "question", etc.
    content: str
    bypass_rate_limit: bool = False
    sender: str = "test_endpoint"
    via: str = "SMS"      # non-"SMS" prints a "printed by <via>" footer (e.g. megamind)
    url: Optional[str] = None  # with intent_type "url": shown under the title and printed as a QR code


class SmsSendRequest(BaseModel):
    """Outbound SMS that also gets mirrored into the Telegram thread."""
    recipient: str        # E.164, e.g. +13125550199
    message: str
    via: str = "api"      # free-text label for who sent it (claude, megamind, ...)

@app.on_event("startup")
async def startup():
    """Initialize on startup"""
    if not os.path.exists("/app/config/.expected-mount"):
        logger.error(
            "FATAL: sentinel /app/config/.expected-mount missing — /app/config looks like "
            "a Docker-auto-created empty dir, not the real bind mount. Refusing to start."
        )
        raise SystemExit(2)
    logger.info("PrintBot starting up...")
    if configured_key():
        logger.info("API key check enabled (open: /health, /webhook/sms-gate)")
    else:
        logger.warning("API key check DISABLED: PRINTBOT_API_KEY is empty")
    await router.connect_printer()
    await job_queue.load_from_disk()
    await router.process_queue()
    router.start_queue_worker()
    telegram.start()
    logger.info("PrintBot ready")

@app.on_event("shutdown")
async def shutdown():
    """Cleanup on shutdown"""
    logger.info("PrintBot shutting down...")
    await call_sessions.shutdown()
    await telegram.stop()
    await router.stop_queue_worker()
    await router.disconnect_printer()
    await job_queue.save_to_disk()

@app.get("/health")
async def health():
    """Health check endpoint"""
    return {
        "status": "ok",
        "timestamp": datetime.utcnow().isoformat(),
        "printer_connected": router.printer_connected
    }

@app.post("/webhook/sms-gate")
async def smsgate_webhook(request: Request, background_tasks: BackgroundTasks):
    """
    Webhook receiver from capcom6 SMS Gateway for Android (local mode).
    Handles sms:received now; mms:received is logged for the photo-printing wire-up.
    """
    try:
        raw = await request.body()

        signing_key = os.getenv("SMSGATE_SIGNING_KEY", "").strip()
        if signing_key:
            sig = request.headers.get("x-signature", "")
            ts = request.headers.get("x-timestamp", "")
            if not _verify_smsgate_signature(raw, ts, sig, signing_key):
                logger.warning("SMS Gateway webhook rejected: bad signature")
                return {"status": "unauthorized", "message": "Invalid signature"}

        try:
            raw_payload = json.loads(raw or b"{}")
        except json.JSONDecodeError as e:
            logger.warning(f"SMS Gateway webhook: invalid JSON ({e})")
            return {"status": "invalid_payload", "message": "Body is not JSON"}

        if not isinstance(raw_payload, dict):
            return {"status": "invalid_payload", "message": "Expected JSON object"}

        record, event_type = _normalize_smsgate_payload(raw_payload)

        if event_type == "mms:received":
            # Notification only — actual content arrives via mms:downloaded.
            inner = raw_payload.get("payload") or {}
            logger.info(
                "mms:received notification: id=%s sender=%s size=%s",
                inner.get("messageId"),
                inner.get("sender"),
                inner.get("size"),
            )
            return {"status": "accepted", "message": "MMS notification received"}

        if event_type == "mms:downloaded":
            inner = raw_payload.get("payload") or {}
            sender = _normalize_e164_us(
                inner.get("sender") or inner.get("phoneNumber")
            )
            timestamp = inner.get("receivedAt") or datetime.utcnow().isoformat()
            message_id = str(inner.get("messageId") or "")

            attachments = inner.get("attachments") or []
            image_att = next(
                (
                    a for a in attachments
                    if isinstance(a, dict)
                    and str(a.get("contentType", "")).lower().startswith("image/")
                ),
                None,
            )

            # Caption priority: payload.body (the typed message text), then any
            # text/plain attachment as a fallback for clients that put it there.
            caption = str(inner.get("body") or "").strip()
            if not caption:
                text_att = next(
                    (
                        a for a in attachments
                        if isinstance(a, dict)
                        and str(a.get("contentType", "")).lower().startswith("text/")
                    ),
                    None,
                )
                if text_att:
                    try:
                        caption = base64.b64decode(
                            text_att.get("data") or "", validate=False
                        ).decode("utf-8", errors="replace").strip()
                    except Exception as e:
                        logger.warning("Failed to decode MMS text attachment: %s", e)

            # Text-only MMS (e.g. long SMS carrier-upgraded to MMS): route to
            # the regular text-message pipeline so it prints like an SMS would.
            if not image_att:
                if caption:
                    logger.info(
                        "mms:downloaded text-only: id=%s sender=%s chars=%d (routing as SMS)",
                        message_id, sender, len(caption),
                    )
                    if router.is_duplicate_message(sender, caption, timestamp):
                        return {"status": "duplicate", "message": "Already received"}
                    rate_limited, remaining = router.check_rate_limit(sender)
                    if rate_limited:
                        return {
                            "status": "rate_limited",
                            "message": f"Too many messages. Try again in {remaining} seconds.",
                        }
                    sender_label_text = router._resolve_sender_label(sender) or sender
                    background_tasks.add_task(
                        telegram.forward_sms,
                        sender_phone=sender,
                        sender_label=sender_label_text,
                        message=caption,
                        timestamp=timestamp,
                    )
                    background_tasks.add_task(
                        router.process_message,
                        message=caption,
                        sender=sender,
                        timestamp=timestamp,
                    )
                    return {"status": "accepted", "message": "Text MMS will print shortly"}
                logger.info(
                    "mms:downloaded ignored (no image, no body): id=%s sender=%s parts=%d",
                    message_id, sender, len(attachments),
                )
                return {"status": "ignored", "message": "No printable content"}

            try:
                image_bytes = base64.b64decode(image_att.get("data") or "", validate=False)
            except Exception as e:
                logger.error("Failed to decode MMS attachment for %s: %s", message_id, e)
                return {"status": "error", "message": "Bad attachment encoding"}

            if not image_bytes:
                logger.warning("Empty image bytes for MMS %s", message_id)
                return {"status": "error", "message": "Empty attachment"}

            logger.info(
                "mms:downloaded: id=%s sender=%s name=%s bytes=%d caption=%r",
                message_id, sender, image_att.get("name"), len(image_bytes), caption,
            )

            # Dedupe on messageId (a synthetic body distinguishes from same-sender SMS)
            if router.is_duplicate_message(sender, f"mms:{message_id}", timestamp):
                logger.info("Duplicate mms:downloaded dropped for %s (id=%s)", sender, message_id)
                return {"status": "duplicate", "message": "Already processed"}

            rate_limited, remaining = router.check_rate_limit(sender)
            if rate_limited:
                logger.warning(
                    "Rate limit hit for %s on photo, cooldown: %ds", sender, remaining
                )
                return {
                    "status": "rate_limited",
                    "message": f"Too many messages. Try again in {remaining} seconds.",
                }

            sender_label = router._resolve_sender_label(sender) or sender

            background_tasks.add_task(
                telegram.forward_mms,
                sender_phone=sender,
                sender_label=sender_label,
                image_bytes=image_bytes,
                caption=caption,
                image_name=image_att.get("name") or "photo.jpg",
                image_mime=image_att.get("contentType") or "image/jpeg",
                timestamp=timestamp,
            )

            job = {
                "intent_type": "photo",
                "image_bytes": image_bytes,
                "content": caption,
                "sender": sender,
                "sender_display": sender_label,
                "received_at": timestamp,
                "metadata": {
                    "messageId": message_id,
                    "name": image_att.get("name"),
                    "contentType": image_att.get("contentType"),
                },
            }

            background_tasks.add_task(router.print_job, job)
            return {"status": "accepted", "message": "Photo will print shortly"}

        if not record:
            logger.info(
                "SMS Gateway event ignored: event=%s keys=%s",
                event_type or "(missing)",
                sorted(raw_payload.keys()),
            )
            return {"status": "ignored", "event": event_type}

        logger.info(
            f"SMS Gateway webhook normalized: sender={record.phone}, chars={len(record.message)}"
        )

        if router.is_duplicate_message(record.phone, record.message, record.timestamp):
            logger.info(f"Duplicate SMS Gateway webhook dropped for {record.phone}")
            return {"status": "duplicate", "message": "Already received"}

        rate_limited, remaining_cooldown = router.check_rate_limit(record.phone)
        if rate_limited:
            logger.warning(
                f"Rate limit hit for {record.phone}, cooldown: {remaining_cooldown}s"
            )
            return {
                "status": "rate_limited",
                "message": f"Too many messages. Try again in {remaining_cooldown} seconds.",
            }

        max_chars = int(os.getenv("MAX_MESSAGE_CHARS", 500))
        if len(record.message) > max_chars:
            logger.info(
                f"Message truncated for {record.phone}: {len(record.message)} -> {max_chars}"
            )
            record.message = record.message[:max_chars]

        effective_timestamp = record.timestamp or datetime.utcnow().isoformat()

        sender_label = router._resolve_sender_label(record.phone) or record.phone
        background_tasks.add_task(
            telegram.forward_sms,
            sender_phone=record.phone,
            sender_label=sender_label,
            message=record.message,
            timestamp=effective_timestamp,
        )

        background_tasks.add_task(
            router.process_message,
            message=record.message,
            sender=record.phone,
            timestamp=effective_timestamp,
        )

        return {"status": "accepted", "message": "Your message will be printed shortly"}

    except Exception as e:
        logger.error(f"Error processing SMS Gateway webhook: {e}", exc_info=True)
        return {"status": "error", "message": str(e)}


@app.post("/test/print")
async def test_print(request: TestPrintRequest, background_tasks: BackgroundTasks):
    """
    Manual test endpoint — send JSON directly without an SMS.
    Useful for development and debugging.
    """
    try:
        print_job = {
            "intent_type": request.intent_type,
            "content": request.content,
            "sender": request.sender,
            "via": request.via,
            "timestamp": datetime.utcnow().isoformat(),
            "test_mode": True
        }
        if request.url:
            print_job["metadata"] = {"original_url": request.url}

        logger.info(f"Test print job: {request.intent_type}")
        background_tasks.add_task(router.print_job, print_job)

        return {
            "status": "sent_to_printer",
            "intent_type": request.intent_type,
            "message": "Check the printer"
        }

    except Exception as e:
        logger.error(f"Error in test print: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/sms/send")
async def sms_send(request: SmsSendRequest):
    """Send an outbound SMS *and* mirror it into the Telegram thread.

    Exists so replies sent by tooling (Claude, scripts, megamind) show up in the
    same thread as the inbound messages. Calling the SMS gateway's API directly
    works, but bypasses this bridge — the send then leaves no trace in Telegram.
    """
    ok = await smsgate.send(request.recipient, request.message)

    label = router._resolve_sender_label(request.recipient) or request.recipient
    status = "✅ Sent" if ok else "❌ Failed to send"
    await telegram.send_message(
        f"📤 <b>{status} to {_escape_html(label)}</b>"
        f" (<code>{_escape_html(request.recipient)}</code>)"
        f"\n<i>via {_escape_html(request.via)}</i>\n\n"
        f"<pre>{_escape_html(request.message)}</pre>"
    )
    return {"status": "sent" if ok else "failed", "recipient": request.recipient}


@app.get("/sms/inbox")
async def sms_inbox(
    since: str = Query(..., description="ISO-8601 time; only messages at or after it are returned"),
    limit: int = Query(100, ge=1, le=1000),
):
    """Texts the burner phone has received at or after `since`, newest first.

    Proxies the phone's /inbox so a remote caller needs only the printbot key,
    not the phone's own login. `received` is in UTC.
    """
    since_utc = _parse_since(since)
    if since_utc is None:
        raise HTTPException(
            status_code=400,
            detail="since must be an ISO-8601 time, for example 2026-12-04T15:00:00Z",
        )
    try:
        messages = await smsgate.inbox(since_utc, limit)
    except SMSGateError as e:
        logger.warning(f"sms/inbox failed: {e}")
        raise HTTPException(status_code=502, detail=str(e))
    return {"messages": messages}


@app.post("/test/photo")
async def test_photo(background_tasks: BackgroundTasks):
    """
    Print the procedural ski-mask fixture. No params — generates fresh
    PNG bytes in-process and pipes to the photo intent.
    """
    try:
        from photo_fixtures import make_skimask
        image_bytes = make_skimask()
        job = {
            "intent_type": "photo",
            "image_bytes": image_bytes,
            "sender": "test_endpoint",
            "received_at": datetime.utcnow().isoformat(),
            "test_mode": True,
        }
        logger.info(f"Test photo job: {len(image_bytes)} bytes")
        background_tasks.add_task(router.print_job, job)
        return {
            "status": "sent_to_printer",
            "intent_type": "photo",
            "image_bytes": len(image_bytes),
        }
    except Exception as e:
        logger.error(f"Error in test photo: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


class CallOpenRequest(BaseModel):
    """Open a held-open call receipt. Blocks other print jobs until closed."""
    session_id: str
    content: str
    title: Optional[str] = "INCOMING CALL"
    feed_lines: int = 7          # paper advanced so the caller ID clears the cutter
    timestamp: Optional[str] = None


class CallAppendRequest(BaseModel):
    session_id: str
    content: str
    feed_lines: int = 0


class CallCloseRequest(BaseModel):
    session_id: str
    content: Optional[str] = None
    via: str = "collie manatee"


@app.post("/call/open")
async def call_open(request: CallOpenRequest):
    """Start a call receipt: prints the caller ID, feeds, holds the paper.

    Deliberately synchronous rather than a background task — the caller needs
    to know whether it actually got the printer before it starts tracking a
    call it cannot finish printing.
    """
    try:
        await call_sessions.open(
            session_id=request.session_id,
            title=request.title,
            content=request.content,
            feed_lines=request.feed_lines,
            timestamp=request.timestamp,
        )
        return {"status": "open", **call_sessions.status()}
    except CallSessionBusy as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        logger.error(f"call/open failed: {e}", exc_info=True)
        raise HTTPException(status_code=503, detail=str(e))


@app.post("/call/append")
async def call_append(request: CallAppendRequest):
    """Add to the open call receipt without cutting."""
    try:
        await call_sessions.append(
            request.session_id, request.content, request.feed_lines
        )
        return {"status": "appended", **call_sessions.status()}
    except CallSessionUnknown as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"call/append failed: {e}", exc_info=True)
        raise HTTPException(status_code=503, detail=str(e))


@app.post("/call/close")
async def call_close(request: CallCloseRequest):
    """Finish the call receipt, cut, and release the printer."""
    try:
        await call_sessions.close(
            request.session_id, content=request.content, via=request.via
        )
        return {"status": "closed", "session_id": request.session_id}
    except CallSessionUnknown as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"call/close failed: {e}", exc_info=True)
        raise HTTPException(status_code=503, detail=str(e))


@app.get("/call/status")
async def call_status():
    return call_sessions.status()


@app.get("/queue/status")
async def queue_status():
    """Get current job queue status"""
    return {
        "pending_jobs": len(job_queue.queue),
        "jobs": [j for j in job_queue.queue]
    }

@app.post("/queue/retry")
async def retry_queued_jobs(background_tasks: BackgroundTasks):
    """Manually trigger retry of failed jobs"""
    logger.info("Manual retry triggered for queued jobs")
    background_tasks.add_task(router.process_queue)
    return {"status": "retry_started"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)

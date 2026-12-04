"""
CallSessionManager — one held-open receipt at a time.

Ordinary print jobs are self-contained: router.print_job takes _print_lock,
prints, cuts, releases. A call receipt is not. It opens when the phone starts
ringing and stays open until the call resolves, which can be minutes, because
the caller ID has to be readable while it is still ringing and the outcome is
not known until it ends.

There is one strip of paper, so a session holds _print_lock for its entire
lifetime and everything else queues behind it. That head-of-line blocking is
the intended behaviour, not a side effect -- an SMS landing in the middle of a
call receipt ruins both receipts.

The watchdog is what makes holding a lock that long safe. If whatever opened
the session dies -- host reboot, listener crash, a hangup that never arrives --
the session force-closes after CALL_SESSION_MAX_SECONDS and the queue drains.
Without it, one lost BYE would stop the printer permanently, including the
05:00 task list, and the failure would look like dead hardware.
"""

import asyncio
import os
from datetime import datetime
from typing import Optional

from logger import setup_logger

logger = setup_logger(__name__)


class CallSessionBusy(Exception):
    """A different call receipt is already open."""


class CallSessionUnknown(Exception):
    """No open session, or the session_id does not match the open one."""


class CallSessionManager:
    def __init__(self, router):
        self.router = router
        self.session_id: Optional[str] = None
        self.opened_at: Optional[float] = None
        self._done: Optional[asyncio.Event] = None
        self._holder: Optional[asyncio.Task] = None
        self._watchdog: Optional[asyncio.Task] = None
        # Long enough for a full ring-out plus a bounded wait on a transcript,
        # short enough that a wedged session self-heals within one coffee.
        self.max_seconds = int(os.getenv("CALL_SESSION_MAX_SECONDS", 300))
        # How long open() will wait for an in-flight ordinary job to finish.
        self.acquire_timeout = int(os.getenv("CALL_SESSION_ACQUIRE_TIMEOUT", 20))

    def status(self) -> dict:
        return {
            "open": self.session_id is not None,
            "session_id": self.session_id,
            "held_seconds": (
                round(asyncio.get_event_loop().time() - self.opened_at, 1)
                if self.opened_at is not None
                else None
            ),
            "max_seconds": self.max_seconds,
        }

    async def _hold(self, ready: asyncio.Event, done: asyncio.Event) -> None:
        """Own _print_lock for the session's lifetime.

        A lock has to be acquired and released inside one coroutine, but a
        session spans several HTTP requests. So the lock lives here, in a task
        that parks on `done` until close() sets it.
        """
        async with self.router._print_lock:
            ready.set()
            await done.wait()

    async def open(
        self,
        session_id: str,
        title: Optional[str],
        content,
        feed_lines: int = 7,
        timestamp: Optional[str] = None,
    ) -> None:
        if self.session_id is not None:
            raise CallSessionBusy(f"session {self.session_id} is already open")

        # Same lazy init as router.print_job. Safe despite the look of it:
        # single event loop, and there is no await between the test and the
        # assignment, so no other coroutine can interleave.
        if self.router._print_lock is None:
            self.router._print_lock = asyncio.Lock()

        printer = self.router.printer
        if printer is None:
            raise RuntimeError("printer not configured")

        ready, done = asyncio.Event(), asyncio.Event()
        holder = asyncio.create_task(self._hold(ready, done))
        try:
            await asyncio.wait_for(ready.wait(), timeout=self.acquire_timeout)
        except asyncio.TimeoutError:
            done.set()
            await asyncio.gather(holder, return_exceptions=True)
            raise RuntimeError(
                f"printer busy for {self.acquire_timeout}s, refusing to open a call receipt"
            )

        try:
            await printer.session_begin(
                title, timestamp or datetime.utcnow().isoformat(), content
            )
            await printer.session_feed(feed_lines)
        except Exception:
            # Never leave the lock held on a failed open.
            done.set()
            await asyncio.gather(holder, return_exceptions=True)
            raise

        self.session_id = session_id
        self.opened_at = asyncio.get_event_loop().time()
        self._done, self._holder = done, holder
        self._watchdog = asyncio.create_task(self._watch(session_id))
        self.router.printer_connected = True
        logger.info(f"Call receipt opened: {session_id}")

    async def _watch(self, session_id: str) -> None:
        try:
            await asyncio.sleep(self.max_seconds)
        except asyncio.CancelledError:
            return
        if self.session_id != session_id:
            return
        logger.warning(
            f"Call receipt {session_id} exceeded {self.max_seconds}s; force-closing"
        )
        try:
            await self.close(
                session_id,
                content="\n[no hangup seen — receipt closed by watchdog]",
                _from_watchdog=True,
            )
        except Exception as exc:
            logger.error(f"Watchdog failed to close {session_id}: {exc}", exc_info=True)
            await self._release()

    def _check(self, session_id: str) -> None:
        if self.session_id is None:
            raise CallSessionUnknown("no call receipt is open")
        if session_id != self.session_id:
            raise CallSessionUnknown(
                f"session {session_id} is not the open one ({self.session_id})"
            )

    async def append(self, session_id: str, content, feed_lines: int = 0) -> None:
        self._check(session_id)
        await self.router.printer.session_append(content)
        if feed_lines:
            await self.router.printer.session_feed(feed_lines)

    async def close(
        self,
        session_id: str,
        content=None,
        via: str = "collie manatee",
        _from_watchdog: bool = False,
    ) -> None:
        self._check(session_id)
        if not _from_watchdog and self._watchdog is not None:
            self._watchdog.cancel()
        try:
            await self.router.printer.session_end(content, via=via)
        finally:
            await self._release()
            logger.info(f"Call receipt closed: {session_id}")

    async def _release(self) -> None:
        """Drop the lock and clear state. Must never raise."""
        if self._done is not None:
            self._done.set()
        if self._holder is not None:
            await asyncio.gather(self._holder, return_exceptions=True)
        self.session_id = None
        self.opened_at = None
        self._done = self._holder = self._watchdog = None

    async def shutdown(self) -> None:
        """Close any open session so a restart cannot strand the lock."""
        if self.session_id is None:
            return
        logger.info("Closing open call receipt for shutdown")
        try:
            await self.close(self.session_id, content="\n[printbot restarting]")
        except Exception:
            await self._release()

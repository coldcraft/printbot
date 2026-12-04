"""
Shared test setup.

The app is imported with no printer, no Telegram bot and no phone: the startup
event never runs (the TestClient is used without its context manager), the
project's .env is not loaded, and every route that would print or send is
replaced by a stub that only records the call.
"""

import os
import sys
import tempfile

import pytest

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

# Before `import main`: logs and the job queue go to a temp dir, the real .env
# stays unread, and nothing left in the environment can reach a real service.
os.environ["LOG_DIR"] = tempfile.mkdtemp(prefix="printbot-tests-")
for _name in (
    "PRINTBOT_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "SMSGATE_BASE_URL",
    "SMSGATE_USERNAME",
    "SMSGATE_PASSWORD",
    "SMSGATE_SIGNING_KEY",
):
    os.environ[_name] = ""

import dotenv  # noqa: E402

dotenv.load_dotenv = lambda *args, **kwargs: False

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

API_KEY = "test-key-0123456789"


class Recorder:
    """Async stub that records its calls and returns a fixed value."""

    def __init__(self, result=None):
        self.calls = []
        self.result = result

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.result


@pytest.fixture
def stubs(monkeypatch):
    """Replace everything that would print, send or call out."""
    recorded = {
        "print_job": Recorder(),
        "process_queue": Recorder(),
        "process_message": Recorder(),
        "sms_send": Recorder(result=True),
        "telegram_send": Recorder(result=True),
        "telegram_forward_sms": Recorder(),
        "call_open": Recorder(),
        "call_append": Recorder(),
        "call_close": Recorder(),
    }
    monkeypatch.setattr(main.router, "print_job", recorded["print_job"])
    monkeypatch.setattr(main.router, "process_queue", recorded["process_queue"])
    monkeypatch.setattr(main.router, "process_message", recorded["process_message"])
    monkeypatch.setattr(main.smsgate, "send", recorded["sms_send"])
    monkeypatch.setattr(main.telegram, "send_message", recorded["telegram_send"])
    monkeypatch.setattr(main.telegram, "forward_sms", recorded["telegram_forward_sms"])
    monkeypatch.setattr(main.call_sessions, "open", recorded["call_open"])
    monkeypatch.setattr(main.call_sessions, "append", recorded["call_append"])
    monkeypatch.setattr(main.call_sessions, "close", recorded["call_close"])
    return recorded


@pytest.fixture
def client(stubs):
    return TestClient(main.app)


@pytest.fixture
def api_key(monkeypatch):
    """Turn the key check on."""
    monkeypatch.setenv("PRINTBOT_API_KEY", API_KEY)
    return API_KEY

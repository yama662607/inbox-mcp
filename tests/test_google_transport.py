from __future__ import annotations

import json
import asyncio

import pytest
from googleapiclient.errors import HttpError
from httplib2 import Response

from inbox_mcp import gmail
from inbox_mcp.core import google_auth


class FakeRequest:
    def __init__(self, result=None, exc: Exception | None = None) -> None:
        self.result = result
        self.exc = exc
        self.calls = 0

    def execute(self, *, num_retries: int = 0):
        assert num_retries == 0
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.result


class FlakyRequest:
    def __init__(self) -> None:
        self.calls = 0

    def execute(self, *, num_retries: int = 0):
        assert num_retries == 0
        self.calls += 1
        if self.calls < 3:
            raise TimeoutError("temporary timeout")
        return {"ok": True}


def test_execute_google_request_retries_transport_errors(monkeypatch) -> None:
    monkeypatch.setenv("INBOX_MCP_GOOGLE_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("INBOX_MCP_GOOGLE_BASE_BACKOFF_SEC", "0")
    monkeypatch.setattr(google_auth.time, "sleep", lambda _seconds: None)

    request = FlakyRequest()
    assert google_auth.execute_google_request(request) == {"ok": True}
    assert request.calls == 3


def test_execute_google_request_does_not_retry_forbidden(monkeypatch) -> None:
    monkeypatch.setenv("INBOX_MCP_GOOGLE_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("INBOX_MCP_GOOGLE_BASE_BACKOFF_SEC", "0")
    monkeypatch.setattr(google_auth.time, "sleep", lambda _seconds: None)
    request = FakeRequest(
        exc=HttpError(Response({"status": "403", "reason": "Forbidden"}), b"no")
    )

    with pytest.raises(HttpError):
        google_auth.execute_google_request(request)
    assert request.calls == 1


class FakeLabels:
    def list(self, *, userId: str):  # noqa: N803 - Google API uses camel-ish args
        assert userId == "me"
        return FakeRequest({"labels": [{"id": "INBOX", "name": "INBOX"}]})


class FakeMessages:
    def get(self, *, userId: str, id: str, format: str):  # noqa: A002,N803
        assert userId == "me"
        assert format == "metadata"
        if id == "bad":
            return FakeRequest(exc=ValueError("message unavailable"))
        return FakeRequest(
            {
                "id": id,
                "threadId": "thread-ok",
                "labelIds": ["INBOX"],
                "payload": {
                    "headers": [
                        {"name": "From", "value": "sender@example.com"},
                        {"name": "Subject", "value": "Hello"},
                        {"name": "Message-ID", "value": "<msg@example.com>"},
                    ]
                },
                "snippet": "hello",
            }
        )


class FakeUsers:
    def labels(self):
        return FakeLabels()

    def messages(self):
        return FakeMessages()


class FakeGmailService:
    def users(self):
        return FakeUsers()


def test_gmail_batch_read_email_returns_partial_results(monkeypatch) -> None:
    monkeypatch.setattr(gmail, "get_gmail_service", lambda: FakeGmailService())

    raw = asyncio.run(
        gmail.gmail_batch_read_email(
            gmail.GmailBatchReadEmailInput(
                message_ids=["ok", "bad"], format="metadata"
            )
        )
    )
    result = json.loads(raw)

    assert result["count"] == 1
    assert result["messages"][0]["id"] == "ok"
    assert result["errors"][0]["message_id"] == "bad"
    assert "message unavailable" in result["errors"][0]["error"]

"""Gmail tools for inbox_mcp.

Registers the ``gmail_*`` MCP tools against the shared FastMCP instance. Read
tools return message/thread summaries and bodies; write tools resolve label
names to IDs and apply them via ``users.messages.batchModify``.

The Gmail API (``google-api-python-client``) is **synchronous**, so every
blocking call — building the service *and* ``.execute()`` — is wrapped in
``asyncio.to_thread``.

Body-returning tools (:func:`gmail_batch_read_email`,
:func:`gmail_read_email_thread`) pass every extracted body through
``masking.sanitize`` before returning it. In Phase 1 that is a passthrough, but
the call site must exist so Phase 2 can drop in the real pipeline.
"""

from __future__ import annotations

import asyncio
import base64
import json
import urllib.parse
from email.message import EmailMessage
from email.utils import make_msgid
from html.parser import HTMLParser

from pydantic import BaseModel, ConfigDict, Field

from .app import mcp
from .core.errors import handle_error
from .core.google_auth import execute_google_request, get_gmail_service
from .logging_setup import get_logger
from .masking import desanitize, sanitize

logger = get_logger(__name__)

_USER_ID = "me"

# Headers we surface in summaries.
_SUMMARY_HEADERS = ("From", "Subject", "Date", "To", "Cc", "Message-ID")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
class _HTMLTextExtractor(HTMLParser):
    """Minimal HTML -> text stripper using the stdlib parser.

    Drops ``<script>``/``<style>`` content and collapses tags to whitespace.
    Good enough to hand a readable plaintext body to the agent when an email
    only ships HTML; it is not a full renderer.
    """

    _SKIP = {"script", "style", "head", "title"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in ("br", "p", "div", "tr", "li"):
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        text = "".join(self._chunks)
        # Collapse runs of blank lines / trailing whitespace.
        lines = [line.strip() for line in text.splitlines()]
        out: list[str] = []
        blank = False
        for line in lines:
            if line:
                out.append(line)
                blank = False
            elif not blank:
                out.append("")
                blank = True
        return "\n".join(out).strip()


def _html_to_text(html: str) -> str:
    parser = _HTMLTextExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # pragma: no cover - malformed HTML should not crash a read
        logger.warning("HTML parse failed; returning raw HTML stripped of feed errors")
    return parser.get_text()


def _decode_b64url(data: str) -> str:
    """Decode a Gmail base64url body part to a UTF-8 string (lenient)."""
    if not data:
        return ""
    raw = base64.urlsafe_b64decode(data.encode("ascii"))
    return raw.decode("utf-8", errors="replace")


def _headers_to_dict(headers: list[dict]) -> dict[str, str]:
    """Index selected headers case-insensitively into a flat dict."""
    wanted = {h.lower() for h in _SUMMARY_HEADERS}
    out: dict[str, str] = {}
    for h in headers or []:
        name = h.get("name", "")
        if name.lower() in wanted:
            out[name.lower()] = h.get("value", "")
    return out


def apple_mail_url(message_id: str) -> str | None:
    """Build an Apple Mail ``message://`` deep link from an RFC Message-ID.

    Strips surrounding ``<>``, URL-encodes the inner id, and wraps it in the
    encoded angle brackets Apple Mail expects. Returns ``None`` when there is no
    usable message id.
    """
    if not message_id:
        return None
    inner = message_id.strip()
    if inner.startswith("<") and inner.endswith(">"):
        inner = inner[1:-1]
    if not inner:
        return None
    encoded = urllib.parse.quote(inner, safe="")
    return "message://%3c" + encoded + "%3e"


def gmail_url(gmail_id: str) -> str | None:
    """Build a browser Gmail deep link to a message by its Gmail API id.

    Opens the message in Gmail on the web. ``u/0`` targets the first signed-in
    browser account; adjust the index if the job-hunting account is not account 0.
    """
    if not gmail_id:
        return None
    return f"https://mail.google.com/mail/u/0/#all/{gmail_id}"


def _looks_like_html_stub(text: str) -> bool:
    """True if a text/plain part is just a 'view this in HTML' placeholder.

    Many HTML-only emails ship a tiny text/plain alternative that only tells the
    reader to open an HTML-capable mail client (e.g. "このメールはHTMLメールが見ら
    れるメーラーでご覧下さい。"). Such a stub carries no real content and should be
    ignored in favour of the HTML-derived text.
    """
    t = text.strip()
    if not t:
        return True
    if len(t) <= 120:
        low = t.lower()
        markers = ("html", "ご覧", "見られ", "view this", "view it in", "ブラウザ", "クリック")
        return any(m in low for m in markers)
    return False


def _extract_body(payload: dict) -> str:
    """Walk a message payload and return the best plaintext body.

    Prefers ``text/plain``, but falls back to ``text/html`` stripped to text when
    the plain part is empty or a "view this in an HTML mailer" stub (common for
    HTML-only marketing / invitation mail). Walks nested ``multipart/*`` parts.
    The returned text is NOT yet sanitized; the caller must pass it through
    :func:`masking.sanitize`.
    """
    plain_parts: list[str] = []
    html_parts: list[str] = []

    def walk(part: dict) -> None:
        mime = part.get("mimeType", "")
        body = part.get("body", {}) or {}
        data = body.get("data")
        subparts = part.get("parts")

        if subparts:
            for sub in subparts:
                walk(sub)
            return

        if not data:
            return
        decoded = _decode_b64url(data)
        if mime == "text/plain":
            plain_parts.append(decoded)
        elif mime == "text/html":
            html_parts.append(decoded)

    walk(payload or {})

    plain_text = "\n".join(p for p in plain_parts if p).strip()
    html_text = _html_to_text("\n".join(html_parts)) if html_parts else ""

    # Fall back to the HTML-derived text when the plain part is empty or just a
    # "view this email in HTML" stub, so the agent sees the real content.
    if html_text and _looks_like_html_stub(plain_text):
        return html_text
    if plain_text:
        return plain_text
    return html_text


def _summary_from_message(msg: dict, name_map: dict[str, str] | None = None) -> dict:
    """Build a compact summary dict from a (metadata-or-full) message resource."""
    headers = _headers_to_dict(msg.get("payload", {}).get("headers", []))
    message_id = headers.get("message-id", "")
    label_ids = msg.get("labelIds", [])
    return {
        "id": msg.get("id"),
        "threadId": msg.get("threadId"),
        "from": sanitize(headers.get("from", "")),
        "subject": sanitize(headers.get("subject", "")),
        "date": headers.get("date", ""),
        "snippet": sanitize(msg.get("snippet", "")),
        "labelIds": label_ids,
        "labels": _label_names(label_ids, name_map or {}),
        "message_id": message_id,
        "apple_mail_url": apple_mail_url(message_id),
        "gmail_url": gmail_url(msg.get("id")),
    }


def _list_labels(service) -> list[dict]:
    """Return all labels for the account (synchronous)."""
    resp = execute_google_request(
        service.users().labels().list(userId=_USER_ID),
        operation="gmail labels list",
    )
    return resp.get("labels", [])


def _label_name_map(service) -> dict[str, str]:
    """Map every Gmail label ID to its display name (synchronous).

    System labels (UNREAD, INBOX, CATEGORY_*) map id->id; user labels map the
    opaque ``Label_<n>`` id to its human name (e.g. ``AI-Target/University``).
    Fetch once per tool call and reuse for all messages in the batch.
    """
    return {lb["id"]: lb["name"] for lb in _list_labels(service)}


def _label_names(label_ids: list[str], name_map: dict[str, str]) -> list[str]:
    """Resolve raw label IDs to display names, leaving unknown IDs unchanged.

    Lets the daily-run agent route by label *name* (e.g. detect
    ``AI-Target/University``) instead of the opaque IDs Gmail returns.
    """
    return [name_map.get(lid, lid) for lid in label_ids or []]


def _resolve_label_ids(
    service,
    names: list[str],
    *,
    create_missing: bool,
) -> tuple[list[str], list[str]]:
    """Resolve label *names* to IDs, optionally creating missing ones.

    Returns ``(resolved_ids, unresolved_names)``. System label names (e.g.
    ``UNREAD``, ``INBOX``, ``STARRED``) are also matched. Matching is
    case-insensitive on the display name. Synchronous — call inside a thread.
    """
    if not names:
        return [], []

    labels = _list_labels(service)
    by_name: dict[str, str] = {lb["name"].lower(): lb["id"] for lb in labels}

    resolved: list[str] = []
    unresolved: list[str] = []
    for name in names:
        key = name.lower()
        label_id = by_name.get(key)
        if label_id is not None:
            resolved.append(label_id)
            continue
        if create_missing:
            created = (
                service.users()
                .labels()
                .create(
                    userId=_USER_ID,
                    body={
                        "name": name,
                        "labelListVisibility": "labelShow",
                        "messageListVisibility": "show",
                    },
                )
            )
            created = execute_google_request(created, operation="gmail label create")
            by_name[key] = created["id"]
            resolved.append(created["id"])
            logger.info("Created Gmail label %r -> %s", name, created["id"])
        else:
            unresolved.append(name)
    return resolved, unresolved


def _apply_labels_sync(
    service,
    message_ids: list[str],
    add_label_names: list[str],
    remove_label_names: list[str],
    create_missing_labels: bool,
) -> dict:
    """Resolve labels and batchModify the given messages (synchronous)."""
    add_ids, add_missing = _resolve_label_ids(
        service, add_label_names, create_missing=create_missing_labels
    )
    remove_ids, remove_missing = _resolve_label_ids(
        service, remove_label_names, create_missing=False
    )

    applied = False
    if message_ids and (add_ids or remove_ids):
        body: dict = {"ids": message_ids}
        if add_ids:
            body["addLabelIds"] = add_ids
        if remove_ids:
            body["removeLabelIds"] = remove_ids
        execute_google_request(
            service.users().messages().batchModify(userId=_USER_ID, body=body),
            operation="gmail messages batchModify",
        )
        applied = True

    return {
        "modified_count": len(message_ids) if applied else 0,
        "message_ids": message_ids,
        "added_label_ids": add_ids,
        "removed_label_ids": remove_ids,
        "unresolved_add_labels": add_missing,
        "unresolved_remove_labels": remove_missing,
    }


# --------------------------------------------------------------------------- #
# Input models
# --------------------------------------------------------------------------- #
class GmailSearchEmailsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(
        ...,
        description=(
            "Gmail search query using Gmail's search syntax, e.g. "
            "'from:recruiter@example.com is:unread newer_than:7d' or "
            "'label:job-hunting subject:interview'."
        ),
    )
    tags: list[str] = Field(
        default_factory=list,
        description=(
            "Optional label names to AND into the query (each becomes "
            "'label:<tag>'). Convenience filter on top of 'query'."
        ),
    )
    max_results: int = Field(
        20,
        ge=1,
        le=500,
        description="Maximum number of message summaries to return (1-500).",
    )
    page_token: str | None = Field(
        None,
        description="Opaque pagination token from a prior call's 'next_page_token'.",
    )


class GmailSearchEmailIdsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(
        ...,
        description="Gmail search query (same syntax as gmail_search_emails).",
    )
    max_results: int = Field(
        100,
        ge=1,
        le=500,
        description="Maximum number of message IDs to return (1-500).",
    )
    page_token: str | None = Field(
        None,
        description="Opaque pagination token from a prior call's 'next_page_token'.",
    )


class GmailBatchReadEmailInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_ids: list[str] = Field(
        ...,
        min_length=1,
        max_length=100,
        description="Gmail message IDs to fetch full bodies for (1-100).",
    )
    format: str = Field(
        "full",
        description=(
            "Gmail message format. 'full' (default) returns the parsed payload "
            "with body parts; 'metadata' returns headers only (no body)."
        ),
        pattern="^(full|metadata)$",
    )


class GmailReadEmailThreadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thread_id: str = Field(
        ...,
        description="Gmail thread ID (the 'threadId' from a message summary).",
    )


class GmailApplyLabelsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_ids: list[str] = Field(
        ...,
        min_length=1,
        max_length=1000,
        description="Gmail message IDs to modify (1-1000 per batchModify call).",
    )
    add_label_names: list[str] = Field(
        default_factory=list,
        description=(
            "Label display names to add (e.g. ['AI-Processed']). Resolved to IDs; "
            "set create_missing_labels=true to create any that don't exist."
        ),
    )
    remove_label_names: list[str] = Field(
        default_factory=list,
        description=(
            "Label display names to remove (e.g. ['UNREAD']). Missing labels are "
            "skipped (never created) and reported in 'unresolved_remove_labels'."
        ),
    )
    create_missing_labels: bool = Field(
        False,
        description="If true, create any add-labels that do not already exist.",
    )


class GmailBulkLabelMatchingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(
        ...,
        description="Gmail search query selecting the messages to label.",
    )
    add_label_names: list[str] = Field(
        default_factory=list,
        description="Label display names to add to every matching message.",
    )
    remove_label_names: list[str] = Field(
        default_factory=list,
        description="Label display names to remove from every matching message.",
    )
    create_missing_labels: bool = Field(
        False,
        description="If true, create any add-labels that do not already exist.",
    )
    max_results: int = Field(
        500,
        ge=1,
        le=1000,
        description="Maximum number of matching messages to label in one call.",
    )


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #
@mcp.tool(
    name="gmail_search_emails",
    description=(
        "Search Gmail and return compact message summaries (id, threadId, from, "
        "subject, date, snippet, labelIds). Use Gmail search syntax. Supports "
        "pagination via page_token. Read-only; does not return full bodies."
    ),
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def gmail_search_emails(params: GmailSearchEmailsInput) -> str:
    try:
        query = params.query
        if params.tags:
            tag_clause = " ".join(f"label:{t}" for t in params.tags)
            query = f"{query} {tag_clause}".strip()

        service = await asyncio.to_thread(get_gmail_service)

        def _list() -> dict:
            return execute_google_request(
                service.users()
                .messages()
                .list(
                    userId=_USER_ID,
                    q=query,
                    maxResults=params.max_results,
                    pageToken=params.page_token,
                ),
                operation="gmail messages list",
            )

        listing = await asyncio.to_thread(_list)
        ids = [m["id"] for m in listing.get("messages", [])]
        next_token = listing.get("nextPageToken")

        def _fetch_summaries() -> tuple[list[dict], list[dict]]:
            name_map = _label_name_map(service)
            summaries: list[dict] = []
            errors: list[dict] = []
            for mid in ids:
                try:
                    msg = execute_google_request(
                        service.users()
                        .messages()
                        .get(
                            userId=_USER_ID,
                            id=mid,
                            format="metadata",
                            metadataHeaders=list(_SUMMARY_HEADERS),
                        ),
                        operation=f"gmail message metadata get {mid}",
                    )
                    summaries.append(_summary_from_message(msg, name_map))
                except Exception as exc:  # noqa: BLE001 - preserve partial result
                    errors.append({"message_id": mid, "error": handle_error(exc)})
            return summaries, errors

        summaries, errors = await asyncio.to_thread(_fetch_summaries)

        result = {
            "query": query,
            "count": len(summaries),
            "messages": summaries,
            "next_page_token": next_token,
        }
        if errors:
            result["errors"] = errors
        return json.dumps(result)
    except Exception as e:  # noqa: BLE001 - convert to actionable JSON error
        return json.dumps({"error": handle_error(e)})


@mcp.tool(
    name="gmail_search_email_ids",
    description=(
        "Search Gmail and return only message IDs plus a pagination token. "
        "Cheaper than gmail_search_emails when you only need IDs to feed into "
        "gmail_batch_read_email or gmail_apply_labels. Read-only."
    ),
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def gmail_search_email_ids(params: GmailSearchEmailIdsInput) -> str:
    try:
        service = await asyncio.to_thread(get_gmail_service)

        def _list() -> dict:
            return execute_google_request(
                service.users()
                .messages()
                .list(
                    userId=_USER_ID,
                    q=params.query,
                    maxResults=params.max_results,
                    pageToken=params.page_token,
                ),
                operation="gmail message ids list",
            )

        listing = await asyncio.to_thread(_list)
        messages = listing.get("messages", [])
        ids = [m["id"] for m in messages]

        return json.dumps(
            {
                "query": params.query,
                "count": len(ids),
                "ids": ids,
                "next_page_token": listing.get("nextPageToken"),
            }
        )
    except Exception as e:  # noqa: BLE001
        return json.dumps({"error": handle_error(e)})


@mcp.tool(
    name="gmail_batch_read_email",
    description=(
        "Fetch full content for up to 100 Gmail messages by ID. Returns headers "
        "and a decoded plaintext body for each (text/plain preferred; HTML is "
        "stripped to text when that's all that's available). Bodies are passed "
        "through the masking layer before return. Read-only."
    ),
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def gmail_batch_read_email(params: GmailBatchReadEmailInput) -> str:
    try:
        service = await asyncio.to_thread(get_gmail_service)

        def _fetch() -> tuple[list[dict], list[dict]]:
            name_map = _label_name_map(service)
            out: list[dict] = []
            errors: list[dict] = []
            for mid in params.message_ids:
                try:
                    msg = execute_google_request(
                        service.users()
                        .messages()
                        .get(userId=_USER_ID, id=mid, format=params.format),
                        operation=f"gmail message get {mid}",
                    )
                    payload = msg.get("payload", {})
                    headers = _headers_to_dict(payload.get("headers", []))
                    raw_body = (
                        _extract_body(payload) if params.format == "full" else ""
                    )
                    body = sanitize(raw_body)
                    message_id = headers.get("message-id", "")
                    label_ids = msg.get("labelIds", [])
                    out.append(
                        {
                            "id": msg.get("id"),
                            "threadId": msg.get("threadId"),
                            "labelIds": label_ids,
                            "labels": _label_names(label_ids, name_map),
                            "from": sanitize(headers.get("from", "")),
                            "to": sanitize(headers.get("to", "")),
                            "cc": sanitize(headers.get("cc", "")),
                            "subject": sanitize(headers.get("subject", "")),
                            "date": headers.get("date", ""),
                            "snippet": sanitize(msg.get("snippet", "")),
                            "body": body,
                            "message_id": message_id,
                            "apple_mail_url": apple_mail_url(message_id),
                            "gmail_url": gmail_url(msg.get("id")),
                        }
                    )
                except Exception as exc:  # noqa: BLE001 - preserve partial result
                    errors.append({"message_id": mid, "error": handle_error(exc)})
            return out, errors

        messages, errors = await asyncio.to_thread(_fetch)

        result = {"count": len(messages), "messages": messages}
        if errors:
            result["errors"] = errors
        return json.dumps(result)
    except Exception as e:  # noqa: BLE001
        return json.dumps({"error": handle_error(e)})


@mcp.tool(
    name="gmail_read_email_thread",
    description=(
        "Fetch a full Gmail thread by thread ID: every message in order with "
        "headers and a decoded plaintext body. Bodies are passed through the "
        "masking layer before return. Read-only."
    ),
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def gmail_read_email_thread(params: GmailReadEmailThreadInput) -> str:
    try:
        service = await asyncio.to_thread(get_gmail_service)

        def _fetch() -> dict:
            return execute_google_request(
                service.users()
                .threads()
                .get(userId=_USER_ID, id=params.thread_id, format="full"),
                operation=f"gmail thread get {params.thread_id}",
            )

        thread = await asyncio.to_thread(_fetch)
        name_map = await asyncio.to_thread(_label_name_map, service)

        messages: list[dict] = []
        for msg in thread.get("messages", []):
            payload = msg.get("payload", {})
            headers = _headers_to_dict(payload.get("headers", []))
            body = sanitize(_extract_body(payload))
            message_id = headers.get("message-id", "")
            label_ids = msg.get("labelIds", [])
            messages.append(
                {
                    "id": msg.get("id"),
                    "threadId": msg.get("threadId"),
                    "labelIds": label_ids,
                    "labels": _label_names(label_ids, name_map),
                    "from": sanitize(headers.get("from", "")),
                    "to": sanitize(headers.get("to", "")),
                    "cc": sanitize(headers.get("cc", "")),
                    "subject": sanitize(headers.get("subject", "")),
                    "date": headers.get("date", ""),
                    "snippet": sanitize(msg.get("snippet", "")),
                    "body": body,
                    "message_id": message_id,
                    "apple_mail_url": apple_mail_url(message_id),
                    "gmail_url": gmail_url(msg.get("id")),
                }
            )

        return json.dumps(
            {
                "thread_id": thread.get("id"),
                "count": len(messages),
                "messages": messages,
            }
        )
    except Exception as e:  # noqa: BLE001
        return json.dumps({"error": handle_error(e)})


@mcp.tool(
    name="gmail_apply_labels",
    description=(
        "Add and/or remove labels on specific Gmail messages by ID via "
        "batchModify. Resolves label display names to IDs (case-insensitive; "
        "system labels like UNREAD/INBOX work too). Optionally creates missing "
        "add-labels. Use to mark messages 'AI-Processed' and remove 'UNREAD'."
    ),
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def gmail_apply_labels(params: GmailApplyLabelsInput) -> str:
    try:
        if not params.add_label_names and not params.remove_label_names:
            return json.dumps(
                {
                    "error": (
                        "Nothing to do: provide at least one of add_label_names "
                        "or remove_label_names."
                    )
                }
            )

        service = await asyncio.to_thread(get_gmail_service)
        result = await asyncio.to_thread(
            _apply_labels_sync,
            service,
            params.message_ids,
            params.add_label_names,
            params.remove_label_names,
            params.create_missing_labels,
        )
        return json.dumps(result)
    except Exception as e:  # noqa: BLE001
        return json.dumps({"error": handle_error(e)})


@mcp.tool(
    name="gmail_bulk_label_matching",
    description=(
        "Search Gmail with a query, then add/remove labels on every matching "
        "message in one shot (search + batchModify). Resolves label names to IDs "
        "and can create missing add-labels. Use for bulk tagging of a query."
    ),
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def gmail_bulk_label_matching(params: GmailBulkLabelMatchingInput) -> str:
    try:
        if not params.add_label_names and not params.remove_label_names:
            return json.dumps(
                {
                    "error": (
                        "Nothing to do: provide at least one of add_label_names "
                        "or remove_label_names."
                    )
                }
            )

        service = await asyncio.to_thread(get_gmail_service)

        def _collect_ids() -> list[str]:
            ids: list[str] = []
            page_token: str | None = None
            while len(ids) < params.max_results:
                remaining = params.max_results - len(ids)
                resp = execute_google_request(
                    service.users()
                    .messages()
                    .list(
                        userId=_USER_ID,
                        q=params.query,
                        maxResults=min(remaining, 500),
                        pageToken=page_token,
                    ),
                    operation="gmail bulk label search",
                )
                ids.extend(m["id"] for m in resp.get("messages", []))
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
            return ids[: params.max_results]

        message_ids = await asyncio.to_thread(_collect_ids)

        if not message_ids:
            return json.dumps(
                {
                    "query": params.query,
                    "matched_count": 0,
                    "modified_count": 0,
                    "message_ids": [],
                }
            )

        result = await asyncio.to_thread(
            _apply_labels_sync,
            service,
            message_ids,
            params.add_label_names,
            params.remove_label_names,
            params.create_missing_labels,
        )
        result["query"] = params.query
        result["matched_count"] = len(message_ids)
        return json.dumps(result)
    except Exception as e:  # noqa: BLE001
        return json.dumps({"error": handle_error(e)})


# --------------------------------------------------------------------------- #
# Reply draft (write path; desanitizes before saving — like calendar/slack)
# --------------------------------------------------------------------------- #
_user_email_cache: str | None = None


def _user_email(service) -> str:
    """Return the authenticated account's email address (cached per process)."""
    global _user_email_cache
    if _user_email_cache is None:
        profile = execute_google_request(
            service.users().getProfile(userId=_USER_ID),
            operation="gmail profile get",
        )
        _user_email_cache = profile.get("emailAddress", "")
    return _user_email_cache


class GmailCreateReplyDraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to: str = Field(
        ...,
        min_length=1,
        description=(
            "Reply recipient — pass the ORIGINAL email's masked `from` value "
            "(e.g. '\"Name\" <<EMAIL_ab12cd>>'); the tool desanitizes the token "
            "to the real address. The token MUST come from a read in THIS run "
            "(the masking vault is per-process)."
        ),
    )
    subject: str = Field(
        ...,
        min_length=1,
        description="Original subject (may contain tokens). 'Re: ' is prepended if absent.",
    )
    body: str = Field(
        ...,
        min_length=1,
        description=(
            "The reply body to draft (the masked text you composed). PII tokens "
            "are restored to real values before saving; [REDACTED:*] secrets stay "
            "redacted and are never resurrected."
        ),
    )
    thread_id: str = Field(
        ...,
        min_length=1,
        description="The original message's `threadId` (keeps the draft in-thread).",
    )
    in_reply_to: str = Field(
        ...,
        min_length=1,
        description=(
            "The original message's RFC822 Message-ID, e.g. '<abc@mail.example.com>' "
            "(the `message_id` field from a read). Used for In-Reply-To/References."
        ),
    )
    references: str | None = Field(
        None,
        description=(
            "Optional existing References header chain from the original; the "
            "original Message-ID is appended automatically. Omit if unknown."
        ),
    )


@mcp.tool(
    name="gmail_create_reply_draft",
    description=(
        "Create a threaded REPLY draft to an email in Gmail (it syncs to Apple "
        "Mail's Drafts via IMAP). Pass the original message's from/subject/"
        "threadId/message_id plus your composed reply body. PII tokens in the "
        "recipient/subject/body are restored to real values before saving; "
        "secrets stay redacted. Returns a self-minted RFC822 Message-ID and the "
        "Apple Mail deep link (message://) to the draft, plus the Gmail web draft "
        "URL as a fallback. Does NOT send."
    ),
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def gmail_create_reply_draft(params: GmailCreateReplyDraftInput) -> str:
    try:
        # De-anon human-facing fields IN THIS PROCESS RUN (same pattern as the
        # calendar/slack write paths). Recipient token -> real address.
        to_addr = desanitize(params.to)
        subject = desanitize(params.subject)
        body = desanitize(params.body)
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        references = (
            f"{params.references} {params.in_reply_to}".strip()
            if params.references
            else params.in_reply_to
        )

        service = await asyncio.to_thread(get_gmail_service)

        def _create() -> dict:
            sender = _user_email(service)
            domain = sender.split("@", 1)[1] if "@" in sender else "inbox-mcp.local"
            minted = make_msgid(idstring="inbox-mcp", domain=domain)

            mime = EmailMessage()
            mime["To"] = to_addr
            if sender:
                mime["From"] = sender
            mime["Subject"] = subject
            mime["In-Reply-To"] = params.in_reply_to
            mime["References"] = references
            mime["Message-ID"] = minted
            mime.set_content(body)

            raw = base64.urlsafe_b64encode(mime.as_bytes()).decode()
            created = execute_google_request(
                service.users()
                .drafts()
                .create(
                    userId=_USER_ID,
                    body={"message": {"raw": raw, "threadId": params.thread_id}},
                ),
                operation="gmail draft create",
            )
            draft_id = created["id"]
            draft_msg_id = created["message"]["id"]
            # Read the stored Message-ID back in case Gmail reformatted it.
            stored = execute_google_request(
                service.users()
                .drafts()
                .get(userId=_USER_ID, id=draft_id, format="metadata"),
                operation=f"gmail draft metadata get {draft_id}",
            )
            headers = _headers_to_dict(
                stored.get("message", {}).get("payload", {}).get("headers", [])
            )
            return {
                "draft_id": draft_id,
                "draft_message_id": draft_msg_id,
                "message_id": headers.get("message-id") or minted,
            }

        result = await asyncio.to_thread(_create)
        logger.info(
            "Created reply draft %s on thread %s", result["draft_id"], params.thread_id
        )
        rfc_id = result["message_id"]
        return json.dumps(
            {
                "draft_id": result["draft_id"],
                "message_id": rfc_id,
                "apple_mail_url": apple_mail_url(rfc_id),
                "gmail_draft_url": "https://mail.google.com/mail/u/0/#all/"
                + result["draft_message_id"],
                "subject": subject,
            }
        )
    except Exception as e:  # noqa: BLE001
        return json.dumps({"error": handle_error(e)})

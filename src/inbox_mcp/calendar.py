"""Google Calendar tools for inbox_mcp.

Registers two async tools on the shared FastMCP instance:

* ``calendar_upsert_event`` — idempotently create/update an event in the
  secondary calendar resolved from config (keyed by 'university'/'job_hunting').
  Idempotency is keyed on the event's ``iCalUID``: a re-run with the same UID
  updates the existing event instead of creating a duplicate.
* ``calendar_list_events`` — read-only listing of upcoming events.

``google-api-python-client`` is synchronous, so every service build and
``.execute()`` call is wrapped in :func:`asyncio.to_thread`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import date, timedelta

from googleapiclient.errors import HttpError
from pydantic import BaseModel, ConfigDict, Field

from .app import mcp
from .config import get_settings
from .core.errors import handle_error
from .core.google_auth import execute_google_request, get_calendar_service
from .logging_setup import get_logger
from .masking import desanitize

logger = get_logger(__name__)

# iCalUID suffix so generated UIDs are recognizably ours and collision-free
# against UIDs minted elsewhere.
_UID_DOMAIN = "inbox-mcp"

_CALENDAR_KEY_DESC = (
    "Routing key for the target secondary calendar. Must match a key configured "
    "via a GOOGLE_CALENDAR_ID_<KEY> environment variable (the lowercased <KEY> "
    "suffix), e.g. 'work' for GOOGLE_CALENDAR_ID_WORK. An unconfigured key returns "
    "a clear error listing the configured keys."
)


def _generate_ical_uid(calendar_key: str, summary: str, start_iso: str) -> str:
    """Derive a stable iCalUID from the event's identity.

    Same (calendar_key, summary, start_iso) -> same UID, so callers that omit an
    explicit UID still get idempotent upserts across re-runs.
    """
    digest = hashlib.sha1(
        f"{calendar_key}|{summary}|{start_iso}".encode("utf-8")
    ).hexdigest()
    return f"{digest}@{_UID_DOMAIN}"


class CalendarUpsertEventInput(BaseModel):
    """Inputs for :func:`calendar_upsert_event`."""

    model_config = ConfigDict(extra="forbid")

    calendar_key: str = Field(
        ...,
        description=_CALENDAR_KEY_DESC,
        min_length=1,
    )
    summary: str = Field(
        ...,
        min_length=1,
        description="Event title shown in the calendar.",
    )
    start_iso: str = Field(
        ...,
        min_length=1,
        description=(
            "Event start. A datetime like '2026-06-20T14:00:00' (interpreted in "
            "`timezone`) creates a TIMED event. A bare date like '2026-09-19' "
            "(no time) creates an ALL-DAY event."
        ),
    )
    end_iso: str = Field(
        ...,
        min_length=1,
        description=(
            "Event end. Use a datetime for timed events (must be after "
            "`start_iso`). For an all-day event pass a bare date; the same date "
            "as `start_iso` is fine (one all-day day)."
        ),
    )
    timezone: str = Field(
        "Asia/Tokyo",
        min_length=1,
        description="IANA timezone name applied to start/end. Default Asia/Tokyo.",
    )
    description: str | None = Field(
        None,
        description="Optional longer event description / notes.",
    )
    location: str | None = Field(
        None,
        description="Optional human-readable location.",
    )
    ical_uid: str | None = Field(
        None,
        description=(
            "Optional explicit iCalUID for idempotency. If omitted, a stable UID "
            "is derived from (calendar_key, summary, start_iso). Re-running with "
            "the same UID updates the existing event instead of duplicating it."
        ),
    )
    url: str | None = Field(
        None,
        description=(
            "Optional source URL (e.g. the originating email/posting). Stored as "
            "a 'source' link on the event and appended to the description."
        ),
    )


class CalendarListEventsInput(BaseModel):
    """Inputs for :func:`calendar_list_events`."""

    model_config = ConfigDict(extra="forbid")

    calendar_key: str = Field(
        ...,
        description=_CALENDAR_KEY_DESC,
        min_length=1,
    )
    time_min_iso: str | None = Field(
        None,
        description=(
            "Lower bound (inclusive) for an event's end time, as an "
            "RFC3339/ISO-8601 datetime with offset, e.g. "
            "'2026-06-17T00:00:00+09:00'. Omit to list from now."
        ),
    )
    time_max_iso: str | None = Field(
        None,
        description=(
            "Upper bound (exclusive) for an event's start time, as an "
            "RFC3339/ISO-8601 datetime with offset. Omit for no upper bound."
        ),
    )
    max_results: int = Field(
        20,
        ge=1,
        le=250,
        description="Maximum number of events to return (1-250). Default 20.",
    )


_DATE_ONLY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _is_date_only(value: str) -> bool:
    """True if ``value`` is a bare ``YYYY-MM-DD`` date (no time component)."""
    return bool(_DATE_ONLY_RE.fullmatch(value.strip()))


def _start_end_blocks(data: CalendarUpsertEventInput) -> tuple[dict, dict]:
    """Build the Calendar API ``start``/``end`` blocks (timed or all-day).

    A bare ``YYYY-MM-DD`` start (no time) produces an ALL-DAY event using
    ``start.date`` / ``end.date``. Google treats the all-day end date as
    EXCLUSIVE, so a single-day event ends on the following day; when ``end_iso``
    is the same date as (or before) the start, it is bumped to start + 1 day.
    A datetime start produces a timed event with ``timezone``.
    """
    if _is_date_only(data.start_iso):
        start_date = data.start_iso.strip()
        if _is_date_only(data.end_iso) and data.end_iso.strip() > start_date:
            end_date = data.end_iso.strip()
        else:
            end_date = (date.fromisoformat(start_date) + timedelta(days=1)).isoformat()
        return {"date": start_date}, {"date": end_date}
    return (
        {"dateTime": data.start_iso, "timeZone": data.timezone},
        {"dateTime": data.end_iso, "timeZone": data.timezone},
    )


def _build_event_body(data: CalendarUpsertEventInput, ical_uid: str) -> dict:
    """Construct the Calendar API event resource from validated input.

    Human-facing text (summary / description / location) is run through
    :func:`desanitize` so reversible PII tokens are restored to real names before
    the event is written to Google. Secrets stay ``[REDACTED:*]`` (desanitize only
    restores PII tokens). ``data.url`` is a URL, not prose, so it is left as-is.
    The iCalUID is derived upstream from the *tokenized* summary so idempotency is
    stable across runs; only the body sent to Google is desanitized here.
    """
    summary = desanitize(data.summary)
    location = desanitize(data.location) if data.location else None
    description = desanitize(data.description) if data.description else None
    if data.url:
        # Surface the source link in the description too, for clients that don't
        # render the structured 'source' field.
        suffix = f"Source: {data.url}"
        description = f"{description}\n\n{suffix}" if description else suffix

    start_block, end_block = _start_end_blocks(data)
    body: dict = {
        "iCalUID": ical_uid,
        "summary": summary,
        "start": start_block,
        "end": end_block,
    }
    if description is not None:
        body["description"] = description
    if location is not None:
        body["location"] = location
    if data.url:
        body["source"] = {"title": summary, "url": data.url}
    return body


def _upsert_event_sync(data: CalendarUpsertEventInput, calendar_id: str, ical_uid: str) -> dict:
    """Synchronous upsert. Runs inside asyncio.to_thread.

    Looks up an existing event by iCalUID; updates it if found, otherwise imports
    a new event carrying that iCalUID so future runs are idempotent.
    """
    service = get_calendar_service()
    body = _build_event_body(data, ical_uid)

    existing = execute_google_request(
        service.events().list(
            calendarId=calendar_id, iCalUID=ical_uid, showDeleted=False
        ),
        operation="calendar events list by iCalUID",
    )
    items = existing.get("items", [])

    if items:
        event_id = items[0]["id"]
        result = execute_google_request(
            service.events().update(
                calendarId=calendar_id, eventId=event_id, body=body
            ),
            operation=f"calendar event update {event_id}",
        )
        return {"action": "updated", "event": result}

    # No existing event with this UID — import_ preserves the supplied iCalUID
    # (events().insert() would mint a new UID and break idempotency). Some
    # calendars/configs reject import_ (e.g. 403); fall back to insert(), which
    # still accepts an iCalUID on a calendar the user owns.
    try:
        result = execute_google_request(
            service.events().import_(calendarId=calendar_id, body=body),
            operation="calendar event import",
        )
    except HttpError as import_err:
        logger.warning(
            "events.import_ failed (%s); falling back to events.insert",
            getattr(import_err, "status_code", "?"),
        )
        result = execute_google_request(
            service.events().insert(calendarId=calendar_id, body=body),
            operation="calendar event insert",
        )
    return {"action": "created", "event": result}


@mcp.tool(
    annotations={
        "title": "Upsert calendar event",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }
)
async def calendar_upsert_event(data: CalendarUpsertEventInput) -> str:
    """Create or update an event in the secondary calendar (idempotent by iCalUID).

    Writes only to the secondary calendar resolved from config for
    ``calendar_key`` — never the primary calendar. If an event with the same
    iCalUID already exists it is updated in place; otherwise a new event is
    created with that iCalUID so subsequent runs do not duplicate it.
    """
    try:
        settings = get_settings()
        calendar_id = settings.require_calendar_id(data.calendar_key)
        ical_uid = data.ical_uid or _generate_ical_uid(
            data.calendar_key, data.summary, data.start_iso
        )

        outcome = await asyncio.to_thread(
            _upsert_event_sync, data, calendar_id, ical_uid
        )

        event = outcome["event"]
        logger.info(
            "Calendar %s event %s on %s (uid=%s)",
            outcome["action"],
            event.get("id"),
            data.calendar_key,
            ical_uid,
        )
        return json.dumps(
            {
                "action": outcome["action"],
                "calendar_key": data.calendar_key,
                "ical_uid": ical_uid,
                "event_id": event.get("id"),
                "html_link": event.get("htmlLink"),
                "summary": event.get("summary"),
                "start": event.get("start"),
                "end": event.get("end"),
            }
        )
    except Exception as e:  # noqa: BLE001 - convert to actionable JSON for the agent
        return json.dumps({"error": handle_error(e)})


def _list_events_sync(
    calendar_id: str,
    time_min_iso: str | None,
    time_max_iso: str | None,
    max_results: int,
) -> list[dict]:
    """Synchronous event listing. Runs inside asyncio.to_thread."""
    service = get_calendar_service()
    params: dict = {
        "calendarId": calendar_id,
        "maxResults": max_results,
        "singleEvents": True,
        "orderBy": "startTime",
    }
    if time_min_iso is not None:
        params["timeMin"] = time_min_iso
    if time_max_iso is not None:
        params["timeMax"] = time_max_iso

    response = execute_google_request(
        service.events().list(**params),
        operation="calendar events list",
    )
    return response.get("items", [])


@mcp.tool(
    annotations={
        "title": "List calendar events",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }
)
async def calendar_list_events(data: CalendarListEventsInput) -> str:
    """List events from the secondary calendar for ``calendar_key`` (read-only).

    Returns events expanded into single instances and ordered by start time.
    """
    try:
        settings = get_settings()
        calendar_id = settings.require_calendar_id(data.calendar_key)

        items = await asyncio.to_thread(
            _list_events_sync,
            calendar_id,
            data.time_min_iso,
            data.time_max_iso,
            data.max_results,
        )

        events = [
            {
                "event_id": item.get("id"),
                "ical_uid": item.get("iCalUID"),
                "summary": item.get("summary"),
                "start": item.get("start"),
                "end": item.get("end"),
                "location": item.get("location"),
                "html_link": item.get("htmlLink"),
                "status": item.get("status"),
            }
            for item in items
        ]
        logger.info(
            "Listed %d calendar events on %s", len(events), data.calendar_key
        )
        return json.dumps(
            {
                "calendar_key": data.calendar_key,
                "count": len(events),
                "events": events,
            }
        )
    except Exception as e:  # noqa: BLE001 - convert to actionable JSON for the agent
        return json.dumps({"error": handle_error(e)})

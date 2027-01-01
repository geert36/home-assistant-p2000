"""Helpers for working with P2000 meldingen (notifications)."""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Any

from .const import (
    EVENT_MELDING,
    EVENT_VERVOLGMELDING,
    MAX_EVENTS_PER_UPDATE,
    MAX_MELDING_AGE_MINUTES,
    SEEN_IDS_LIMIT,
)

_LOGGER = logging.getLogger(__name__)


def to_float(value: Any) -> float | None:
    """Convert API coordinates to floats, accepting comma decimals."""
    if value in (None, ""):
        return None
    if isinstance(value, str):
        value = value.strip().replace(",", ".")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_location(data: dict[str, Any]) -> tuple[float | None, float | None]:
    """Return (latitude, longitude), or (None, None) when unknown.

    The API sends 0, 0 when it could not determine the location.
    """
    latitude = to_float(data.get("latitude"))
    longitude = to_float(data.get("longitude"))
    if latitude is None or longitude is None or (latitude == 0 and longitude == 0):
        return None, None
    return latitude, longitude


def parse_prio1(value: Any) -> bool:
    """Interpret the prio1 field, which the API may send as int, str, or bool."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes"}


def melding_attributes(data: dict[str, Any]) -> dict[str, Any]:
    """Build the user-facing attributes for a single melding."""
    capcodes = data.get("capcodes") or []
    latitude, longitude = parse_location(data)

    return {
        "melding": data.get("melding"),
        "tekstmelding": data.get("tekstmelding"),
        "dienst": data.get("dienst", "Onbekend"),
        "regio": data.get("regio", "Onbekend"),
        "plaats": data.get("plaats"),
        "postcode": data.get("postcode", "Onbekend"),
        "straat": data.get("straat"),
        "datum": data.get("datum"),
        "tijd": data.get("tijd"),
        "prio1": parse_prio1(data.get("prio1")),
        "brandinfo": data.get("brandinfo", "Onbekend"),
        "grip": data.get("grip"),
        "capcodes": capcodes,
        "capcodes_str": ", ".join(
            f"{c.get('capcode')} ({c.get('omschrijving')})"
            for c in capcodes
            if isinstance(c, dict)
        ),
        "latitude": latitude,
        "longitude": longitude,
    }


def event_type_for(melding: dict[str, Any]) -> str:
    """Return the event type: a follow-up message has a parent melding."""
    return EVENT_VERVOLGMELDING if melding.get("parent_id") else EVENT_MELDING


def event_attributes(melding: dict[str, Any]) -> dict[str, Any]:
    """Build the attributes that accompany a melding event."""
    return {
        "id": melding.get("id"),
        "parent_id": melding.get("parent_id"),
        **melding_attributes(melding),
    }


def flatten_meldingen(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten API groups into single messages.

    The API groups follow-up pager messages for the same incident as
    ``subitems`` of the first message. Every message has its own id; a
    follow-up gets ``parent_id`` set to the id of the first message.
    """
    flat: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue

        head = {key: value for key, value in group.items() if key != "subitems"}
        head["parent_id"] = None
        flat.append(head)

        for sub in group.get("subitems") or []:
            if isinstance(sub, dict):
                flat.append({**sub, "parent_id": group.get("id")})

    return flat


def _melding_id(melding: dict[str, Any]) -> str | None:
    """Return the melding id as a string, or None when it has none."""
    value = melding.get("id")
    if value in (None, ""):
        return None
    return str(value)


def _id_sort_key(melding_id: str) -> tuple[int, int, str]:
    """Sort numeric ids numerically (oldest first), others after them."""
    if melding_id.isdigit():
        return (0, int(melding_id), "")
    return (1, 0, melding_id)


def melding_age(melding: dict[str, Any], now: datetime) -> timedelta | None:
    """Return how long ago a melding was sent, or None when unclear.

    The API gives ``datum`` as "31-12" (no year) and ``tijd`` as "12:03" or,
    when there are follow-ups, "12:02 - 12:03"; the last time is used. ``now``
    must be in the time zone of the API.
    """
    date_match = re.fullmatch(r"(\d{1,2})-(\d{1,2})", str(melding.get("datum")).strip())
    times = re.findall(r"(\d{1,2}):(\d{2})", str(melding.get("tijd")))
    if not date_match or not times:
        return None

    day, month = (int(part) for part in date_match.groups())
    first, last = (tuple(int(part) for part in times[i]) for i in (0, -1))

    ages = []
    for year in (now.year - 1, now.year, now.year + 1):
        try:
            sent = datetime(year, month, day, *last, tzinfo=now.tzinfo)
        except ValueError:
            continue
        # A range that passes midnight ends on the next day.
        for moment in (sent, sent + timedelta(days=1)) if last < first else (sent,):
            ages.append(now.astimezone(timezone.utc) - moment.astimezone(timezone.utc))

    return min(ages, key=abs, default=None)


def latest_prio1(groups: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the prio 1 melding of the most recently active group that has one."""
    for group in groups:
        if parse_prio1(group.get("prio1")):
            return group
        follow_ups = [
            sub
            for sub in group.get("subitems") or []
            if isinstance(sub, dict) and parse_prio1(sub.get("prio1"))
        ]
        if follow_ups:
            return max(follow_ups, key=lambda sub: _id_sort_key(str(sub.get("id"))))
    return None


class MeldingTracker:
    """Detect messages that were not seen in earlier updates.

    API ids are not monotonic (the list is ordered by last activity and a
    follow-up moves an older group to the top), so new messages are found by
    remembering the ids that were already seen instead of comparing ids.
    """

    def __init__(
        self,
        seen_limit: int = SEEN_IDS_LIMIT,
        max_new: int = MAX_EVENTS_PER_UPDATE,
        max_age: timedelta = timedelta(minutes=MAX_MELDING_AGE_MINUTES),
    ) -> None:
        """Initialize the tracker."""
        self._seen: OrderedDict[str, None] | None = None
        self._seen_limit = seen_limit
        self._max_new = max_new
        self._max_age = max_age

    def update(
        self, groups: list[dict[str, Any]], now: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Return messages not seen before, oldest first.

        The first call only records what is currently there: after a start
        or reload the existing meldingen are not reported as new. With
        ``now``, messages that were sent too long ago are not reported either:
        the API sometimes renumbers its meldingen, which makes old ones look
        new. Messages without a readable time are always reported.
        """
        messages = [
            (message_id, message)
            for message in flatten_meldingen(groups)
            if (message_id := _melding_id(message)) is not None
        ]

        if self._seen is None:
            self._seen = OrderedDict.fromkeys(message_id for message_id, _ in messages)
            return []

        new = [
            (message_id, message)
            for message_id, message in messages
            if message_id not in self._seen
        ]
        new.sort(key=lambda item: _id_sort_key(item[0]))

        for message_id, _ in new:
            self._seen[message_id] = None
        while len(self._seen) > self._seen_limit:
            self._seen.popitem(last=False)

        if now is not None:
            recent = [
                (message_id, message)
                for message_id, message in new
                if (age := melding_age(message, now)) is None or age <= self._max_age
            ]
            if len(recent) < len(new):
                _LOGGER.debug("Ignoring %s old meldingen", len(new) - len(recent))
            new = recent

        if len(new) > self._max_new:
            _LOGGER.warning(
                "%s new meldingen in one update, only reporting the newest %s",
                len(new),
                self._max_new,
            )
            new = new[-self._max_new :]

        return [message for _, message in new]

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from .api import P2000ApiError
from .const import API_TIME_ZONE
from .melding import MeldingTracker, latest_prio1, parse_prio1

_LOGGER = logging.getLogger(__name__)


class P2000DataUpdateCoordinator(DataUpdateCoordinator):
    """Coordinator to manage fetching P2000 data.

    ``data`` is the group that was most recently active (what the sensor
    shows). ``new_meldingen`` holds the messages that appeared in the latest
    update, oldest first, and is empty after a failed update.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: Any,
        api_filter: dict[str, Any],
        update_interval: int = 30,
        prio1_only: bool = False,
    ) -> None:
        """Initialize the update coordinator."""
        self.api = api
        self.api_filter = api_filter
        self.prio1_only = prio1_only
        self.new_meldingen: list[dict[str, Any]] = []
        self._tracker = MeldingTracker()

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name="P2000 Coordinator",
            update_interval=timedelta(seconds=update_interval),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from API and handle exceptions."""
        # Listeners also run after a failed update; make sure they cannot
        # see the messages of the previous update a second time.
        self.new_meldingen = []

        _LOGGER.debug(
            "Fetching P2000 data with filter: %s",
            self.api_filter,
        )

        try:
            groups = await self.api.get_meldingen(self.api_filter)
        except P2000ApiError as err:
            raise UpdateFailed(f"P2000 API request failed: {err}") from err

        time_zone = await dt_util.async_get_time_zone(API_TIME_ZONE)
        new_meldingen = self._tracker.update(groups, datetime.now(time_zone))

        if self.prio1_only:
            new_meldingen = [m for m in new_meldingen if parse_prio1(m.get("prio1"))]
            latest = latest_prio1(groups)
        else:
            latest = groups[0] if groups else None

        self.new_meldingen = new_meldingen

        if latest is None:
            _LOGGER.debug("No notifications for this filter, keeping last known state")
            return self.data or {}

        return latest


type P2000ConfigEntry = ConfigEntry[P2000DataUpdateCoordinator]

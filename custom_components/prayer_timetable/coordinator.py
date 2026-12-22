"""Data coordinator for Prayer Timetable."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import logging
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_COLUMNS,
    CONF_DATE_FORMAT,
    CONF_MONTH,
    CONF_PDF_PATH,
    CONF_YEAR,
    DOMAIN,
    PRAYERS,
)
from .extract import PrayerRow, Timetable, extract_timetable

_LOGGER = logging.getLogger(__name__)


def load_timetable(data: Mapping[str, Any]) -> Timetable:
    """Parse the PDF described by config entry data. Blocking."""
    return extract_timetable(
        Path(data[CONF_PDF_PATH]),
        data.get(CONF_YEAR),
        data.get(CONF_MONTH),
        data.get(CONF_DATE_FORMAT),
        data.get(CONF_COLUMNS),
    )


@dataclass(frozen=True)
class PrayerTimetableData:
    """Current prayer timetable data."""

    today: date
    today_row: PrayerRow | None
    prayer_datetimes: dict[str, datetime]
    next_prayer: str | None
    next_prayer_time: datetime | None
    row_count: int


class PrayerTimetableCoordinator(DataUpdateCoordinator[PrayerTimetableData]):
    """Fetch prayer timetable data from the configured PDF."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            logger=_LOGGER,
            name=DOMAIN,
            update_interval=timedelta(hours=1),
        )
        self.config_entry = entry

    async def _async_update_data(self) -> PrayerTimetableData:
        """Load and parse the PDF timetable."""
        try:
            timetable = await self.hass.async_add_executor_job(load_timetable, self.config_entry.data)
        except Exception as err:  # noqa: BLE001
            raise UpdateFailed(f"Failed to parse prayer timetable PDF: {err}") from err
        if not timetable.rows:
            raise UpdateFailed("Could not match the timetable columns to the prayers")

        today = dt_util.now().date()
        today_row = next((row for row in timetable.rows if row.day == today), None)
        prayer_datetimes = _row_datetimes(today_row) if today_row else {}
        now = dt_util.now()
        upcoming = [(prayer, value) for prayer, value in prayer_datetimes.items() if value >= now]
        next_prayer, next_prayer_time = min(upcoming, key=lambda item: item[1]) if upcoming else (None, None)

        return PrayerTimetableData(
            today=today,
            today_row=today_row,
            prayer_datetimes=prayer_datetimes,
            next_prayer=next_prayer,
            next_prayer_time=next_prayer_time,
            row_count=len(timetable.rows),
        )


def _row_datetimes(row: PrayerRow) -> dict[str, datetime]:
    """Convert a prayer row into timezone-aware datetimes."""
    values = {
        prayer: datetime.combine(row.day, getattr(row, prayer), tzinfo=dt_util.DEFAULT_TIME_ZONE)
        for prayer in PRAYERS
    }
    # In summer Isha can fall after midnight, which is the next calendar day.
    if values["isha"] < values["maghrib"]:
        values["isha"] += timedelta(days=1)
    return values

"""Config flow for Prayer Timetable."""

from __future__ import annotations

import logging
from pathlib import Path
import re
import shutil
from typing import Any

from homeassistant import config_entries
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    FileSelector,
    FileSelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.util import dt as dt_util
import voluptuous as vol

from .const import (
    CONF_COLUMNS,
    CONF_DATE_FORMAT,
    CONF_MONTH,
    CONF_PDF_PATH,
    CONF_PDF_UPLOAD,
    CONF_YEAR,
    DOMAIN,
    PRAYERS,
)
from .coordinator import load_timetable
from .extract import Timetable, TimetableError, month_number

_LOGGER = logging.getLogger(__name__)

DEFAULT_NAME = "Prayer Timetable"
# Two months fit comfortably; a yearly timetable would swamp the dialog.
MAX_PREVIEW_ROWS = 62


def _store_uploaded_pdf(hass: HomeAssistant, file_id: str) -> str:
    """Copy a temporary frontend upload into persistent storage. Blocking."""
    destination_dir = Path(hass.config.path(DOMAIN))
    with process_uploaded_file(hass, file_id) as uploaded_path:
        if uploaded_path.suffix.lower() != ".pdf":
            raise ValueError("The uploaded file must be a PDF")
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = destination_dir / f"{file_id}.pdf"
        shutil.copyfile(uploaded_path, destination)
    return str(destination)


class PrayerTimetableConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Prayer Timetable."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._user_input: dict[str, Any] = {}
        self._name = DEFAULT_NAME
        self._data: dict[str, Any] = {}
        self._timetable: Timetable | None = None
        self._columns_dropped = False
        # An upload that no config entry refers to yet.
        self._stored_upload: Path | None = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        """Choose a PDF for a new timetable."""
        return await self._async_choose_pdf("user", user_input)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None):
        """Choose a new PDF for an existing timetable, keeping its entities."""
        return await self._async_choose_pdf("reconfigure", user_input)

    async def _async_choose_pdf(self, step_id: str, user_input: dict[str, Any] | None):
        """Show and handle the form shared by setup and reconfigure."""
        current = self._get_reconfigure_entry() if step_id == "reconfigure" else None
        if current and not self._user_input:
            # The month is left out: it belongs to the PDF being replaced.
            self._user_input = {
                key: current.data[key]
                for key in (CONF_PDF_PATH, CONF_DATE_FORMAT)
                if key in current.data and not (key == CONF_PDF_PATH and self._is_upload(current.data[key]))
            }
        errors: dict[str, str] = {}

        if user_input is not None:
            data = dict(user_input)
            upload_id = data.pop(CONF_PDF_UPLOAD, "")
            self._user_input = dict(data)
            self._name = data.pop(CONF_NAME, "") or DEFAULT_NAME

            if year := data.get(CONF_YEAR):
                try:
                    data[CONF_YEAR] = int(year)
                except ValueError:
                    errors[CONF_YEAR] = "invalid_year"
                else:
                    if not 2000 <= data[CONF_YEAR] <= 2100:
                        errors[CONF_YEAR] = "invalid_year"

            if month := data.get(CONF_MONTH):
                try:
                    data[CONF_MONTH] = month_number(month)
                except ValueError:
                    errors[CONF_MONTH] = "invalid_month"

            if upload_id:
                # Always consume the upload: the form comes back without it.
                try:
                    stored = await self.hass.async_add_executor_job(_store_uploaded_pdf, self.hass, upload_id)
                except ValueError:
                    errors[CONF_PDF_UPLOAD] = "invalid_pdf"
                except Exception:
                    _LOGGER.exception("Could not store the uploaded PDF")
                    errors[CONF_PDF_UPLOAD] = "upload_failed"
                else:
                    self._discard_upload()
                    self._stored_upload = Path(stored)
                    data[CONF_PDF_PATH] = stored
            elif pdf_path := data.get(CONF_PDF_PATH):
                data[CONF_PDF_PATH] = str(Path(pdf_path).expanduser())
            elif self._stored_upload:
                # Coming back to change the options of the PDF already uploaded.
                data[CONF_PDF_PATH] = str(self._stored_upload)
            elif current:
                data[CONF_PDF_PATH] = current.data[CONF_PDF_PATH]
            else:
                errors["base"] = "pdf_required"

            if not errors:
                self._data = {key: value for key, value in data.items() if value not in (None, "")}
                existing = await self.async_set_unique_id(self._data[CONF_PDF_PATH])
                if existing and (current is None or existing.entry_id != current.entry_id):
                    return self.async_abort(reason="already_configured")
                if error := await self._async_parse_with_current(current):
                    errors[CONF_PDF_PATH if error == "file_not_found" else "base"] = error
                elif self._timetable and self._timetable.rows:
                    return await self.async_step_preview()
                else:
                    return await self.async_step_columns()

        return self.async_show_form(
            step_id=step_id,
            data_schema=_pdf_schema(self._user_input, with_name=current is None),
            errors=errors,
        )

    async def async_step_preview(self, user_input: dict[str, Any] | None = None):
        """Show the parsed times before anything is created."""
        assert self._timetable
        rows = self._timetable.rows
        today = dt_util.now().date()
        notes = list(self._timetable.warnings)
        if self._columns_dropped:
            notes.insert(0, "The columns you chose before do not fit this PDF, so they were detected again.")
        if not rows[0].day <= today <= rows[-1].day:
            notes.append("Today is not in this timetable, so the sensors stay unknown until it starts.")
            if today > rows[-1].day:
                notes[-1] = "This timetable has already ended, so the sensors will be unknown."

        return self.async_show_menu(
            step_id="preview",
            menu_options=(
                ["update", "columns", "reconfigure"]
                if self.source == config_entries.SOURCE_RECONFIGURE
                else ["create", "columns", "user"]
            ),
            description_placeholders={
                "count": str(len(rows)),
                "first": rows[0].day.isoformat(),
                "last": rows[-1].day.isoformat(),
                "notes": "\n".join(f"- ⚠️ {note}" for note in notes),
                "table": _preview_table(self._timetable),
            },
        )

    async def async_step_columns(self, user_input: dict[str, Any] | None = None):
        """Correct which column holds which prayer."""
        assert self._timetable
        errors: dict[str, str] = {}
        if user_input is not None:
            previous = self._data.get(CONF_COLUMNS)
            self._data[CONF_COLUMNS] = {prayer: int(user_input[prayer]) for prayer in PRAYERS}
            if error := await self._async_parse():
                errors["base"] = error
            elif self._timetable.rows:
                self._columns_dropped = False
                return await self.async_step_preview()
            else:
                errors["base"] = "cannot_parse"
            if previous is None:
                self._data.pop(CONF_COLUMNS)
            else:
                self._data[CONF_COLUMNS] = previous

        selector = SelectSelector(
            SelectSelectorConfig(
                mode=SelectSelectorMode.DROPDOWN,
                options=[
                    SelectOptionDict(
                        value=str(index),
                        label=f"{index + 1}. {column.label or 'Column'} ({', '.join(column.samples)})",
                    )
                    for index, column in enumerate(self._timetable.columns)
                ],
            )
        )
        chosen = user_input or {prayer: str(index) for prayer, index in self._timetable.mapping.items()}
        return self.async_show_form(
            step_id="columns",
            data_schema=vol.Schema(
                {
                    vol.Required(prayer, default=chosen[prayer]) if prayer in chosen else vol.Required(prayer): selector
                    for prayer in PRAYERS
                }
            ),
            errors=errors,
        )

    async def async_step_create(self, user_input: dict[str, Any] | None = None):
        """Create the entry the user just approved."""
        self._stored_upload = None
        return self.async_create_entry(title=self._name, data=self._data)

    async def async_step_update(self, user_input: dict[str, Any] | None = None):
        """Switch the existing entry to the timetable the user just approved."""
        entry = self._get_reconfigure_entry()
        replaced = entry.data[CONF_PDF_PATH]
        self._stored_upload = None
        result = self.async_update_reload_and_abort(entry, unique_id=self._data[CONF_PDF_PATH], data=self._data)
        if replaced != self._data[CONF_PDF_PATH] and self._is_upload(replaced):
            await self.hass.async_add_executor_job(Path(replaced).unlink, True)
        return result

    async def _async_parse_with_current(self, current: config_entries.ConfigEntry | None) -> str | None:
        """Parse, reusing what the user settled on for the timetable being updated."""
        if current is None:
            return await self._async_parse()
        if self._data[CONF_PDF_PATH] == current.data[CONF_PDF_PATH]:
            # The file may have been replaced in place, so only fill in the
            # stored period if the PDF does not state one.
            if (error := await self._async_parse_with_columns(current)) != "period_unknown":
                return error
            for key in (CONF_YEAR, CONF_MONTH):
                if key in current.data:
                    self._data.setdefault(key, current.data[key])
        return await self._async_parse_with_columns(current)

    async def _async_parse_with_columns(self, current: config_entries.ConfigEntry) -> str | None:
        """Parse with the stored column choice, if it still exists in this PDF."""
        self._columns_dropped = False
        if columns := current.data.get(CONF_COLUMNS):
            self._data[CONF_COLUMNS] = columns
            if (error := await self._async_parse()) != "columns_changed":
                return error
            self._data.pop(CONF_COLUMNS)
            self._columns_dropped = True
        return await self._async_parse()

    def _is_upload(self, path: str) -> bool:
        """Tell PDFs stored by this flow from files the user manages."""
        file = Path(path)
        return file.parent == Path(self.hass.config.path(DOMAIN)) and bool(re.fullmatch(r"[0-9a-f-]{32,36}", file.stem))

    async def _async_parse(self) -> str | None:
        """Parse the PDF, returning an error key on failure."""
        try:
            self._timetable = await self.hass.async_add_executor_job(load_timetable, self._data)
        except FileNotFoundError:
            return "file_not_found"
        except TimetableError as err:
            _LOGGER.debug("Could not parse %s: %s", self._data[CONF_PDF_PATH], err)
            return err.key
        except Exception:
            _LOGGER.exception("Could not parse %s", self._data[CONF_PDF_PATH])
            return "cannot_parse"
        return None

    @callback
    def _discard_upload(self) -> None:
        """Delete an uploaded PDF that did not end up in a config entry."""
        if self._stored_upload:
            self.hass.async_add_executor_job(self._stored_upload.unlink, True)
            self._stored_upload = None

    @callback
    def async_remove(self) -> None:
        """Clean up when the dialog is closed or the flow finishes."""
        self._discard_upload()


def _preview_table(timetable: Timetable) -> str:
    """Render the parsed rows as a Markdown table."""
    rows = timetable.rows
    if len(rows) > MAX_PREVIEW_ROWS:
        today = dt_util.now().date()
        start = next((index for index, row in enumerate(rows) if row.day >= today.replace(day=1)), 0)
        rows = rows[start : start + 31]
    lines = [
        "| Date | " + " | ".join(prayer.title() for prayer in PRAYERS) + " |",
        "|---" * (len(PRAYERS) + 1) + "|",
    ]
    lines.extend(
        f"| {row.day:%a %d %b} | " + " | ".join(f"{getattr(row, prayer):%H:%M}" for prayer in PRAYERS) + " |"
        for row in rows
    )
    if hidden := len(timetable.rows) - len(rows):
        lines.extend(["", f"…and {hidden} more days."])
    return "\n".join(lines)


def _pdf_schema(user_input: dict[str, Any], with_name: bool) -> vol.Schema:
    """Return the schema for choosing a PDF."""
    name = {vol.Optional(CONF_NAME, default=user_input.get(CONF_NAME, DEFAULT_NAME)): str} if with_name else {}
    return vol.Schema(
        {
            **name,
            vol.Optional(CONF_PDF_UPLOAD): FileSelector(
                FileSelectorConfig(accept="application/pdf,.pdf")
            ),
            # Config-flow schemas are serialized for the frontend.  Keep these
            # inputs as strings and normalize them in async_step_user because
            # voluptuous Any/Coerce validators cannot be serialized. They are
            # suggestions rather than defaults so that they can be cleared.
            **{
                vol.Optional(key, description={"suggested_value": user_input.get(key, "")}): str
                for key in (CONF_PDF_PATH, CONF_YEAR, CONF_MONTH, CONF_DATE_FORMAT)
            },
        }
    )

"""Tests for the config flow.

These need Home Assistant, which only supports recent Python versions:

    uv run --python 3.14 --isolated --with pytest-homeassistant-custom-component \\
        --with habluetooth==7.1.2 python -m pytest --asyncio-mode=auto
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402

from custom_components.prayer_timetable.const import DOMAIN  # noqa: E402

PDF = Path(__file__).parent.parent / "inputs" / "alhikmah.pdf"
UPLOAD_ID = "0f7b27ea4a6449f5a7ee4cfdbbd697f2"


@pytest.fixture(autouse=True)
def _setup(enable_custom_integrations, hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    hass.config.components.add("file_upload")

    @contextmanager
    def uploaded(_hass, _file_id):
        yield PDF

    with patch("custom_components.prayer_timetable.config_flow.process_uploaded_file", uploaded):
        yield


async def _upload(hass):
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    return await hass.config_entries.flow.async_configure(flow["flow_id"], {"pdf_upload": UPLOAD_ID})


async def test_preview_then_create(hass, freezer, tmp_path) -> None:
    freezer.move_to("2026-12-22 10:00:00+00:00")
    await hass.config.async_set_time_zone("Europe/London")
    result = await _upload(hass)

    assert result["type"] is FlowResultType.MENU
    placeholders = result["description_placeholders"]
    assert placeholders["count"] == "31"
    assert "| Tue 22 Dec | 06:18 | 12:11 | 13:16 | 15:32 | 17:32 |" in placeholders["table"]
    assert not placeholders["notes"]
    assert not hass.config_entries.async_entries(DOMAIN)
    assert not hass.states.async_all("sensor")

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "create"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert hass.states.get("sensor.prayer_timetable_fajr_time").state == "06:18"
    assert hass.states.get("sensor.prayer_timetable_next_prayer").state == "dhuhr"
    assert (tmp_path / DOMAIN / f"{UPLOAD_ID}.pdf").exists()


async def test_choose_columns(hass, freezer) -> None:
    freezer.move_to("2026-12-22 10:00:00+00:00")
    result = await _upload(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "columns"})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"fajr": "1", "dhuhr": "4", "asr": "6", "maghrib": "7", "isha": "9"}
    )
    assert "| Tue 22 Dec | 07:30 | 12:45 | 13:21 | 15:32 | 20:15 |" in result["description_placeholders"]["table"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "create"})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.prayer_timetable_isha_time").state == "20:15"


async def test_back_keeps_the_upload(hass, freezer) -> None:
    freezer.move_to("2026-12-22 10:00:00+00:00")
    result = await _upload(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "user"})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"year": "2025"})
    assert result["type"] is FlowResultType.MENU
    assert "different weekday" in result["description_placeholders"]["notes"]
    assert "already ended" in result["description_placeholders"]["notes"]


async def test_closing_the_dialog_deletes_the_upload(hass, tmp_path) -> None:
    result = await _upload(hass)
    stored = tmp_path / DOMAIN / f"{UPLOAD_ID}.pdf"
    assert stored.exists()
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert not stored.exists()
    assert not hass.config_entries.async_entries(DOMAIN)


async def _entry(hass, columns: dict[str, str] | None = None):
    """Create an entry from the December PDF."""
    result = await _upload(hass)
    if columns:
        await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "columns"})
        await hass.config_entries.flow.async_configure(result["flow_id"], columns)
    await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "create"})
    await hass.async_block_till_done()
    return hass.config_entries.async_entries(DOMAIN)[0]


async def _reconfigure(hass, entry):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )


async def test_update_pdf_keeps_the_entities(hass, freezer, tmp_path) -> None:
    freezer.move_to("2026-06-01 10:00:00+00:00")
    await hass.config.async_set_time_zone("Europe/London")
    entry = await _entry(hass)
    assert hass.states.get("sensor.prayer_timetable_fajr_time").state == "unknown"
    entities = set(hass.states.async_entity_ids("sensor"))

    @contextmanager
    def uploaded(_hass, _file_id):
        yield PDF.with_name("oxford.pdf")

    new_id = "1" * 32
    with patch("custom_components.prayer_timetable.config_flow.process_uploaded_file", uploaded):
        result = await _reconfigure(hass, entry)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"pdf_upload": new_id})
    assert result["menu_options"] == ["update", "columns", "reconfigure"]
    assert hass.states.get("sensor.prayer_timetable_fajr_time").state == "unknown"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "update"})
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert hass.states.get("sensor.prayer_timetable_fajr_time").state == "02:58"
    assert set(hass.states.async_entity_ids("sensor")) == entities
    assert [path.stem for path in (tmp_path / DOMAIN).iterdir()] == [new_id]


async def test_update_reuses_chosen_columns(hass, freezer, tmp_path) -> None:
    freezer.move_to("2026-12-22 10:00:00+00:00")
    entry = await _entry(hass, {"fajr": "1", "dhuhr": "4", "asr": "6", "maghrib": "7", "isha": "9"})
    result = await _reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert "| Tue 22 Dec | 07:30 | 12:45 | 13:21 |" in result["description_placeholders"]["table"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "update"})
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    # The PDF in use was kept, so it must not be cleaned up.
    assert (tmp_path / DOMAIN / f"{UPLOAD_ID}.pdf").exists()


async def test_update_says_when_chosen_columns_do_not_fit(hass, freezer) -> None:
    freezer.move_to("2026-12-22 10:00:00+00:00")
    entry = await _entry(hass, {"fajr": "1", "dhuhr": "4", "asr": "6", "maghrib": "7", "isha": "9"})
    result = await _reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"pdf_path": str(PDF.with_name("oxford.pdf"))}
    )
    assert "columns you chose before" in result["description_placeholders"]["notes"]
    assert "| Mon 01 Jun | 02:58 |" in result["description_placeholders"]["table"]


async def test_cancelled_update_changes_nothing(hass, freezer, tmp_path) -> None:
    freezer.move_to("2026-12-22 10:00:00+00:00")
    entry = await _entry(hass)
    before = dict(entry.data)
    result = await _reconfigure(hass, entry)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"pdf_upload": "2" * 32})
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert dict(entry.data) == before
    assert [path.stem for path in (tmp_path / DOMAIN).iterdir()] == [UPLOAD_ID]


async def test_bad_input_is_reported(hass) -> None:
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"year": "soon"})
    assert result["errors"] == {"year": "invalid_year", "base": "pdf_required"}
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"pdf_path": "/nope.pdf"})
    assert result["errors"] == {"pdf_path": "file_not_found"}

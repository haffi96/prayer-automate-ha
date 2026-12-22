"""Tests for the PDF parser."""

from __future__ import annotations

from datetime import date, time
from pathlib import Path

from prayer_automate.extract import PRAYERS, TimetableError, Word, extract_timetable, parse_pages
import pytest

INPUTS = Path(__file__).parent.parent / "inputs"


def times(row) -> list[str]:
    return [f"{getattr(row, prayer):%H:%M}" for prayer in PRAYERS]


def page(*lines: list[tuple[float, str]], top: float = 10) -> list[Word]:
    """Lay out words given as (centre x, text), 5pt per character."""
    return [
        Word(text, x - len(text) * 2.5, x + len(text) * 2.5, top + 12 * index, top + 12 * index + 9)
        for index, line in enumerate(lines)
        for x, text in line
    ]


def rows_of(values: str, days) -> list[list[tuple[float, str]]]:
    """Repeat the same times for several days."""
    return [
        [(0, str(day)), *((40 + 40 * index, value) for index, value in enumerate(values.split()))]
        for day in days
    ]


HEADER = [
    (0, "Date"),
    *((40 + 40 * i, name) for i, name in enumerate(("Fajr", "Sunrise", "Zuhr", "Asr", "Maghrib", "Isha"))),
]
SIMPLE = "5:30 7:00 12:10 3:00 5:10 6:40"


@pytest.mark.parametrize(
    ("name", "count", "first", "last"),
    [
        ("alhikmah", 31, (date(2026, 12, 1), "05:59 12:01 13:15 15:37 17:33"), (date(2026, 12, 31), "06:21 12:15 13:24 15:40 17:39")),
        ("boston", 30, (date(2026, 6, 1), "02:42 13:01 18:35 21:19 22:45"), (date(2026, 6, 30), "02:38 13:07 18:44 21:33 22:45")),
        ("oxford", 30, (date(2026, 6, 1), "02:58 13:03 17:22 21:13 23:08"), (date(2026, 6, 30), "03:00 13:09 17:31 21:26 23:17")),
    ],
)
def test_real_timetables(name, count, first, last) -> None:
    rows = extract_timetable(INPUTS / f"{name}.pdf").rows
    assert len(rows) == count
    for row, (day, expected) in ((rows[0], first), (rows[-1], last)):
        assert row.day == day
        assert " ".join(times(row)) == expected


def test_column_override_selects_jamaa() -> None:
    columns = {"fajr": 1, "dhuhr": 4, "asr": 6, "maghrib": 7, "isha": 9}
    row = extract_timetable(INPUTS / "alhikmah.pdf", columns=columns).rows[0]
    assert times(row) == ["07:00", "12:45", "13:20", "15:37", "20:15"]


def test_starts_then_jamaat_columns() -> None:
    names = ["Fajr", "Sunrise", "Zuhr", "Asr", "Maghrib", "Isha", "Fajr", "Zuhr", "Asr", "Isha"]
    result = parse_pages(
        [
            page(
                [(100, "March 2026")],
                [(40 + 40 * i, name) for i, name in enumerate(names)],
                *rows_of(f"{SIMPLE} 6:00 1:15 3:30 7:30", range(1, 6)),
            )
        ]
    )
    assert times(result.rows[0]) == ["05:30", "12:10", "15:00", "17:10", "18:40"]


def test_side_by_side_months() -> None:
    left = page([(100, "January 2026")], HEADER, *rows_of(SIMPLE, range(1, 32)))
    right = page([(100, "February 2026")], HEADER, *rows_of(SIMPLE.replace("5:30", "5:20"), range(1, 29)))
    shifted = [Word(w.text, w.x0 + 300, w.x1 + 300, w.top, w.bottom) for w in right]
    rows = parse_pages([left + shifted]).rows
    assert len(rows) == 59
    assert (rows[0].fajr, rows[31].day, rows[31].fajr) == (time(5, 30), date(2026, 2, 1), time(5, 20))


def test_month_per_page_and_rollover() -> None:
    pages = [
        page([(100, "Dec 2026")], HEADER, *rows_of(SIMPLE, [30, 31, 1, 2])),
        page([(100, "February 2027")], HEADER, *rows_of(SIMPLE, [1, 2])),
    ]
    assert [row.day.isoformat() for row in parse_pages(pages).rows] == [
        "2026-12-30", "2026-12-31", "2027-01-01", "2027-01-02", "2027-02-01", "2027-02-02",
    ]


@pytest.mark.parametrize(
    "dates",
    [
        ("01/12/2026", "02/12/2026", "03/12/2026"),
        ("12/01/2026", "12/02/2026", "12/03/2026"),
        ("2026-12-01", "2026-12-02", "2026-12-03"),
        ("1-Dec-26", "2-Dec-26", "3-Dec-26"),
    ],
)
def test_full_dates(dates) -> None:
    rows = parse_pages([page([(100, "2026")], HEADER, *rows_of(SIMPLE, dates))]).rows
    assert [row.day for row in rows] == [date(2026, 12, day) for day in (1, 2, 3)]


def test_isha_after_midnight() -> None:
    result = parse_pages([page([(100, "June 2026")], HEADER, *rows_of("2:30 4:40 1:10 6:40 9:40 12:15", [1, 2]))])
    assert times(result.rows[0]) == ["02:30", "13:10", "18:40", "21:40", "00:15"]
    assert not result.warnings


def test_missing_period_is_an_error_not_undated_rows() -> None:
    pages = [page(HEADER, *rows_of(SIMPLE, [1, 2, 3]))]
    with pytest.raises(TimetableError) as err:
        parse_pages(pages)
    assert err.value.key == "period_unknown"
    assert parse_pages(pages, year=2026, month=3).rows[0].day == date(2026, 3, 1)


def test_unknown_headings_leave_the_choice_to_the_user() -> None:
    pages = [page([(100, "March 2026")], *rows_of("5:30 6:00 7:00 12:10 1:00 3:00 5:10 6:40", [1, 2, 3]))]
    result = parse_pages(pages)
    assert (result.rows, result.mapping, len(result.columns)) == ([], {}, 8)
    chosen = parse_pages(pages, columns={"fajr": 0, "dhuhr": 3, "asr": 5, "maghrib": 6, "isha": 7})
    assert times(chosen.rows[0]) == ["05:30", "12:10", "15:00", "17:10", "18:40"]


def test_scan_without_text() -> None:
    with pytest.raises(TimetableError) as err:
        parse_pages([[]])
    assert err.value.key == "no_text"

"""Command line interface for the timetable extractor."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import logging
from pathlib import Path
import sys

from .extract import PRAYERS, TimetableError, extract_timetable, month_number, write_csv


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(description="Extract five daily prayer times from a PDF timetable into CSV.")
    parser.add_argument("pdf", type=Path, help="Input PDF timetable")
    parser.add_argument("output", type=Path, help="Output CSV path")
    parser.add_argument("--year", type=int, help="Year, if the PDF does not show it")
    parser.add_argument("--month", type=month_number, help="Month name or number, if the PDF does not show it")
    parser.add_argument("--date-format", help="Explicit Python strptime format for dates in the PDF")
    parser.add_argument(
        "--columns",
        type=lambda value: dict(zip(PRAYERS, (int(part) - 1 for part in value.split(",")), strict=True)),
        help="Columns for Fajr,Dhuhr,Asr,Maghrib,Isha as numbered in the output, e.g. 2,5,7,8,10",
    )
    parser.add_argument("--debug", action="store_true", help="Log how the PDF was interpreted")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the extractor."""
    args = parse_args(argv)
    if args.debug:
        logging.basicConfig()
        logging.getLogger("prayer_automate").setLevel(logging.DEBUG)
    try:
        timetable = extract_timetable(args.pdf, args.year, args.month, args.date_format, args.columns)
    except FileNotFoundError:
        print(f"PDF not found: {args.pdf}", file=sys.stderr)
        return 2
    except TimetableError as err:
        print(f"{err}. Try --year/--month or --date-format.", file=sys.stderr)
        return 1

    used = {index: prayer for prayer, index in timetable.mapping.items()}
    for index, column in enumerate(timetable.columns):
        chosen = f" -> {used[index]}" if index in used else ""
        print(f"{index + 1:>3}. {column.label or 'Column'} ({', '.join(column.samples)}){chosen}")
    for warning in timetable.warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    if not timetable.rows:
        print("Could not match the columns to the prayers. Choose them with --columns.", file=sys.stderr)
        return 1

    write_csv(timetable.rows, args.output)
    print(f"Wrote {len(timetable.rows)} rows to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

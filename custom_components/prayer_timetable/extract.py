"""Prayer timetable PDF extraction.

The parser works on the position of words on the page rather than on ruled
tables or a fixed column order:

1. Lines holding several times are timetable rows; their times are clustered by
   x position into columns.
2. The prayer names above the rows are matched to runs of columns, so headings
   merged over "Start"/"Jamaa" sub-columns work.
3. The date column is picked by how well it behaves like a Gregorian date, since
   many timetables also print the Hijri day.

Nothing here depends on Home Assistant; the standalone CLI shares this file.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import csv
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
import logging
from pathlib import Path
import re
from statistics import mean, median
import unicodedata

_LOGGER = logging.getLogger(__name__)

PRAYERS = ("fajr", "dhuhr", "asr", "maghrib", "isha")

# Headings that own columns but are not one of the five prayers.
_OTHER = "other"
_SUNRISE = "sunrise"
_HEADINGS = {
    "fajr": "fajr fajar fajir fajer fajur subh subuh sobh الفجر فجر",
    "dhuhr": "dhuhr duhr dhur dhuhur dhohr dhuhar thuhr zuhr zuhur zuhar zhuhr zohr zohar zawwal luhr الظهر ظهر",
    "asr": "asr assr asar العصر عصر",
    "maghrib": "maghrib magrib maghreb magreb maghrab iftar iftaar المغرب مغرب",
    "isha": "isha ishaa esha eshaa ishaaa isyak العشاء عشاء",
    _SUNRISE: "sunrise shuruq shurooq shorook shurouq shuruk sunrises الشروق شروق",
    _OTHER: (
        "imsak imsaak sehri sahar suhoor suhur sahoor zawal zawaal ishraq duha dhuha chasht "
        "jumuah jummah jumah jumma juma khutbah khutba sunset midnight tahajjud qiyam qibla"
    ),
}
HEADING_ALIASES = {alias: name for name, aliases in _HEADINGS.items() for alias in aliases.split()}
# Some PDFs store right-to-left words in visual (reversed) order.
HEADING_ALIASES.update({alias[::-1]: name for alias, name in list(HEADING_ALIASES.items()) if not alias.isascii()})

START = "start"
JAMAA = "jamaa"
_KINDS = {
    START: "start starts begin begins beginning adhan adhaan azan azaan athan athaan adan",
    JAMAA: (
        "jamaa jamaah jamaat jamat jamah jama jammat jamaath jamaatt iqamah iqama iqamat iqaamah "
        "iqaamat iqaama iqamaah congregation jam"
    ),
}
KIND_ALIASES = {alias: kind for kind, aliases in _KINDS.items() for alias in aliases.split()}

_MONTH_NAMES = (
    "january february march april may june july august september october november december"
).split()
MONTHS = {name[:3]: number for number, name in enumerate(_MONTH_NAMES, start=1)}
MONTHS.update({name: number for number, name in enumerate(_MONTH_NAMES, start=1)})
MONTHS["sept"] = 9
_WEEKDAY_NAMES = "monday tuesday wednesday thursday friday saturday sunday".split()
_HIJRI_HEADINGS = (
    "hij isl muh mhr saf rab jum raj sha ram shaw dhu zul zhj zil thul zqd qad"
).split()

TIME_RE = re.compile(
    r"(?<![\d:.])(?P<hour>[01]?\d|2[0-3])[:.](?P<minute>[0-5]\d)(?::[0-5]\d)?(?![\d:]|\.\d)"
    r"\s*(?P<meridiem>[ap]\.?m\b)?",
    re.IGNORECASE,
)
MERIDIEM_RE = re.compile(r"^([ap])\.?m\.?$", re.IGNORECASE)
YEAR_RE = re.compile(r"(?<!\d)20[2-4]\d(?!\d)")
ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)")
NUMERIC_DATE_RE = re.compile(r"(?<!\d)(\d{1,2})([-/.])(\d{1,2})(?:\2(\d{4}|\d{2}))?(?!\d)")

MIN_TIMES_PER_ROW = 4

# Plausible local times in minutes, used only to choose between column layouts.
_WINDOWS = {
    "fajr": (30, 540),
    _SUNRISE: (150, 660),
    "dhuhr": (630, 900),
    "asr": (720, 1260),
    "maghrib": (810, 1439),
    "isha": (900, 1590),
}


class TimetableError(ValueError):
    """The PDF could not be turned into a timetable.

    ``key`` doubles as the config flow translation key.
    """

    def __init__(self, key: str, message: str) -> None:
        """Initialize the error."""
        super().__init__(message)
        self.key = key


@dataclass(frozen=True)
class PrayerRow:
    """Prayer times for one day."""

    day: date
    fajr: time
    dhuhr: time
    asr: time
    maghrib: time
    isha: time


@dataclass(frozen=True)
class Column:
    """A column of times found in the PDF."""

    label: str
    samples: tuple[str, ...]


@dataclass(frozen=True)
class Timetable:
    """Parsed timetable and how it was read.

    ``rows`` is empty when ``mapping`` is: the times were found, but which
    column belongs to which prayer has to come from the user.
    """

    rows: list[PrayerRow]
    columns: list[Column]
    mapping: dict[str, int]
    warnings: list[str]


@dataclass(frozen=True)
class Word:
    """A word and its position on the page."""

    text: str
    x0: float
    x1: float
    top: float
    bottom: float

    @property
    def x(self) -> float:
        """Horizontal centre."""
        return (self.x0 + self.x1) / 2

    @property
    def y(self) -> float:
        """Vertical centre."""
        return (self.top + self.bottom) / 2

    def part(self, start: int, end: int) -> Word:
        """Return a slice of the word with an interpolated position."""
        step = (self.x1 - self.x0) / max(len(self.text), 1)
        return Word(self.text[start:end], self.x0 + start * step, self.x0 + end * step, self.top, self.bottom)


@dataclass(frozen=True)
class _Clock:
    """A printed time, before deciding between AM and PM."""

    word: Word
    hour: int
    minute: int
    meridiem: str | None

    def __str__(self) -> str:
        suffix = f" {self.meridiem}m" if self.meridiem else ""
        return f"{self.hour}:{self.minute:02d}{suffix}"


@dataclass
class _Line:
    """A line of words, with the times separated out."""

    words: list[Word]
    clocks: list[_Clock]

    @property
    def text(self) -> str:
        return " ".join(word.text for word in self.words)


@dataclass
class _Block:
    """Consecutive timetable rows sharing one heading."""

    headings: list[_Line] = field(default_factory=list)
    lines: list[_Line] = field(default_factory=list)
    page_text: str = ""
    centres: list[float] = field(default_factory=list)
    cells: list[dict[int, _Clock]] = field(default_factory=list)
    is_24_hour: bool = False


# --------------------------------------------------------------------------- #
# Words, lines and blocks


def _key(text: str) -> str:
    """Reduce a word to lowercase letters for dictionary lookups."""
    text = unicodedata.normalize("NFKD", text).lower()
    return "".join(char for char in text if char.isalpha())


def _make_line(words: list[Word]) -> _Line:
    """Separate the times on a line from its other words."""
    words = sorted(words, key=lambda word: word.x0)
    clocks: list[_Clock] = []
    others: list[Word] = []
    for word in words:
        matches = list(TIME_RE.finditer(word.text))
        meridiem = MERIDIEM_RE.match(word.text)
        if meridiem and clocks and clocks[-1].meridiem is None and not matches:
            last = clocks[-1]
            clocks[-1] = _Clock(last.word, last.hour, last.minute, meridiem.group(1).lower())
            continue
        if not matches:
            others.append(word)
            continue
        position = 0
        for match in matches:
            if word.text[position : match.start()].strip():
                others.append(word.part(position, match.start()))
            suffix = match.group("meridiem")
            clocks.append(
                _Clock(
                    word.part(match.start("hour"), match.end("minute")),
                    int(match.group("hour")),
                    int(match.group("minute")),
                    suffix[0].lower() if suffix else None,
                )
            )
            position = match.end()
    return _Line(others, clocks)


def _lines(words: Iterable[Word]) -> list[_Line]:
    """Group words into lines."""
    groups: list[list[Word]] = []
    for word in sorted(words, key=lambda word: word.y):
        if groups:
            anchor = groups[-1][0]
            height = min(word.bottom - word.top, anchor.bottom - anchor.top)
            if word.y - anchor.y <= height * 0.5:
                groups[-1].append(word)
                continue
        groups.append([word])
    return [_make_line(group) for group in groups]


def _headings_on(line: _Line) -> list[tuple[str, Word]]:
    """Return the column headings on a line, left to right."""
    found = []
    for word in line.words:
        for match in re.finditer(r"[^/|()&+,\-]+", word.text):
            if name := HEADING_ALIASES.get(_key(match.group())):
                found.append((name, word.part(*match.span())))
    return found


def _is_header(line: _Line) -> bool:
    return len({name for name, _ in _headings_on(line)} & set(PRAYERS)) >= 3


def _is_row(line: _Line) -> bool:
    return len(line.clocks) >= MIN_TIMES_PER_ROW and any(char.isdigit() for char in line.text)


def _split_side_by_side(words: Sequence[Word]) -> list[list[Word]]:
    """Separate months printed next to each other on one page."""
    lines = [line for line in _lines(words) if _is_row(line)]
    edges: list[float] = []
    for line in lines:
        # A second table shows as another date between two runs of times.
        for word in line.words:
            before = sum(clock.word.x < word.x for clock in line.clocks)
            is_date = _weekday(word.text) is not None or re.fullmatch(r"[0-3]?\d", word.text)
            if is_date and before >= MIN_TIMES_PER_ROW and len(line.clocks) - before >= MIN_TIMES_PER_ROW:
                edges.append(word.x0)
                break
    if len(edges) < max(3, len(lines) * 0.5):
        return [list(words)]
    edge = median(edges) - 3
    left = [word for word in words if word.x < edge]
    right = [word for word in words if word.x >= edge]
    return [left, *_split_side_by_side(right)]


def _blocks(pages: Iterable[Sequence[Word]]) -> list[_Block]:
    """Split pages into timetable blocks."""
    blocks: list[_Block] = []
    for page in (part for words in pages for part in _split_side_by_side(words)):
        lines = _lines(page)
        page_text = "\n".join(line.text for line in lines if not _is_row(line))
        block = _Block(page_text=page_text)
        pending: list[_Line] = []
        for line in lines:
            if _is_row(line):
                # A new heading after some rows starts another table.
                if block.lines and any(_is_header(heading) for heading in pending):
                    blocks.append(block)
                    block = _Block(page_text=page_text)
                if not block.lines:
                    block.headings = pending
                block.lines.append(line)
                pending = []
            else:
                pending.append(line)
        if block.lines:
            blocks.append(block)
    for block in blocks:
        _build_columns(block)
    return blocks


def _build_columns(block: _Block) -> None:
    """Cluster the times of a block into columns by x position."""
    clocks = sorted((clock for line in block.lines for clock in line.clocks), key=lambda clock: clock.word.x)
    # Printed times cannot overlap, so centres of neighbouring columns are at
    # least one time-width apart; half of that separates them safely.
    limit = median(clock.word.x1 - clock.word.x0 for clock in clocks) * 0.5
    clusters: list[list[float]] = []
    for clock in clocks:
        if clusters and clock.word.x - clusters[-1][-1] <= limit:
            clusters[-1].append(clock.word.x)
        else:
            clusters.append([clock.word.x])
    block.centres = [mean(cluster) for cluster in clusters]
    block.cells = [
        {_nearest(block.centres, clock.word.x): clock for clock in line.clocks} for line in block.lines
    ]
    block.is_24_hour = any(clock.hour == 0 or clock.hour > 12 for clock in clocks)


def _nearest(centres: Sequence[float], x: float) -> int:
    return min(range(len(centres)), key=lambda index: abs(centres[index] - x))


# --------------------------------------------------------------------------- #
# Times


def _to_time(clock: _Clock, name: str, is_24_hour: bool) -> time:
    """Resolve a printed time to a 24-hour time for the given prayer."""
    hour = clock.hour
    if clock.meridiem and hour <= 12:
        hour = hour % 12 + (12 if clock.meridiem == "p" else 0)
    elif not is_24_hour:
        if name in ("fajr", _SUNRISE):
            hour %= 12
        elif name == "dhuhr":
            # Dhuhr can start before noon, e.g. 11:49 in winter.
            hour += 12 if hour < 6 else 0
        elif name == "isha" and hour in (12, 1, 2):
            # Summer Isha can fall after midnight at high latitudes.
            hour %= 12
        elif hour < 12:
            hour += 12
    return time(hour, clock.minute)


def _minutes(value: time, name: str) -> int:
    """Minutes since midnight, counting an after-midnight Isha as late."""
    minutes = value.hour * 60 + value.minute
    return minutes + 1440 if name == "isha" and value.hour < 4 else minutes


# --------------------------------------------------------------------------- #
# Which column belongs to which prayer


def _describe_columns(block: _Block) -> tuple[list[tuple[str, Word]], list[str | None], list[bool]]:
    """Return the prayer headings, plus each column's start/jamaa kind and sunrise flag."""
    count = len(block.centres)
    kinds: list[str | None] = [None] * count
    skipped = [False] * count
    header_index = next(
        (index for index in range(len(block.headings) - 1, -1, -1) if _is_header(block.headings[index])), None
    )
    if header_index is None:
        return [], kinds, skipped

    # Bilingual timetables repeat the headings; the lowest line is the closest.
    anchors = _headings_on(block.headings[header_index])
    reach = _pitch(block) * 0.6
    for line in block.headings[max(0, header_index - 1) :]:
        for word in line.words:
            key = _key(word.text)
            column = _nearest(block.centres, word.x)
            if abs(block.centres[column] - word.x) > reach:
                continue
            if key in KIND_ALIASES:
                kinds[column] = KIND_ALIASES[key]
            elif HEADING_ALIASES.get(key) in (_SUNRISE, _OTHER):
                skipped[column] = True
    # "Sun" / "Rise" is often wrapped over two lines, but "Sun" is also a day.
    for line in block.headings[header_index:]:
        for word in line.words:
            if _key(word.text) in ("sun", "rise") and word.x > block.centres[0] - reach:
                column = _nearest(block.centres, word.x)
                if abs(block.centres[column] - word.x) <= reach:
                    skipped[column] = True
    return anchors, kinds, skipped


def _pitch(block: _Block) -> float:
    """Typical distance between neighbouring columns."""
    gaps = [right - left for left, right in zip(block.centres, block.centres[1:], strict=False)]
    return median(gaps) if gaps else 1.0


def _column_median(block: _Block, column: int, name: str) -> float:
    """Typical value of a column, read as the given prayer."""
    return median(
        _minutes(_to_time(cells[column], name, block.is_24_hour), name) for cells in block.cells if column in cells
    )


def _group_columns(
    block: _Block, anchors: list[tuple[str, Word]], kinds: list[str | None], skipped: list[bool]
) -> list[str]:
    """Assign each column to a heading.

    Headings and columns run in the same order, so every heading owns a
    (possibly empty) run of columns. Pick the cheapest way to cut the columns
    into runs, given that a heading sits above the first or the middle of its run.
    """
    count = len(block.centres)
    pitch = _pitch(block)

    def cost(name: str, x: float, first: int, last: int) -> float:
        if first == last:
            return 1.0
        run = range(first, last)
        total = min(abs(x - mean(block.centres[i] for i in run)), abs(x - block.centres[first])) / pitch
        # Prefer evenly sized runs when the position alone is ambiguous.
        total += 0.05 * len(run) ** 2
        for index in run:
            if index > first and kinds[index] == START and not skipped[index]:
                total += 2
            if name in _WINDOWS and not skipped[index]:
                low, high = _WINDOWS[name]
                if not low <= _column_median(block, index, name) <= high:
                    total += 2
        if kinds[first] == JAMAA and len(run) > 1 and START in kinds:
            total += 1
        return total

    best: list[tuple[float, list[int]]] = [(0.0, [])] + [(float("inf"), [])] * count
    for name, word in anchors:
        best = [
            min(
                (best[first][0] + cost(name, word.x, first, last), [*best[first][1], last])
                for first in range(last + 1)
                if best[first][0] != float("inf")
            )
            if any(best[first][0] != float("inf") for first in range(last + 1))
            else (float("inf"), [])
            for last in range(count + 1)
        ]

    owners: list[str] = []
    for (name, _), cut in zip(anchors, best[count][1], strict=True):
        owners.extend([name] * (cut - len(owners)))
    return owners


def _map_columns(block: _Block) -> tuple[dict[str, int], list[str]]:
    """Return the start-time column for each prayer, and a label per column."""
    count = len(block.centres)
    anchors, kinds, skipped = _describe_columns(block)
    if anchors:
        owners = _group_columns(block, anchors, kinds, skipped)
    else:
        # No readable heading: only trust layouts that are unambiguous.
        single = ["fajr", _SUNRISE, *PRAYERS[1:]]
        layouts = {
            5: list(PRAYERS),
            6: single,
            10: [prayer for prayer in PRAYERS for _ in range(2)],
            11: ["fajr", "fajr", _SUNRISE, *(prayer for prayer in PRAYERS[1:] for _ in range(2))],
        }
        owners = layouts.get(count, [])

    labels = []
    for index in range(count):
        if skipped[index]:
            parts = ["Sunrise/other"]
        elif owners:
            parts = [owners[index].title(), (kinds[index] or "").title()]
        else:
            parts = [(kinds[index] or "").title()]
        labels.append(" ".join(part for part in parts if part))

    mapping: dict[str, int] = {}
    for prayer in PRAYERS if owners else ():
        candidates = [index for index in range(count) if owners[index] == prayer and not skipped[index]]
        if not candidates:
            return {}, labels
        # The start time is never later than the congregation. Prefer columns
        # labelled as such, then unlabelled ones, then whatever there is.
        rank = {START: 0, None: 1, JAMAA: 2}
        mapping[prayer] = min(
            candidates, key=lambda index: (rank[kinds[index]], _column_median(block, index, prayer), index)
        )

    typical = [_column_median(block, mapping[prayer], prayer) for prayer in PRAYERS if mapping]
    if any(later < earlier for earlier, later in zip(typical, typical[1:], strict=False)):
        _LOGGER.debug("Rejected column mapping %s: prayers out of order", mapping)
        return {}, labels
    return mapping, labels


# --------------------------------------------------------------------------- #
# Dates


@dataclass
class _DayCell:
    """What a row says about its date."""

    day: int | None = None
    month: int | None = None
    year: int | None = None
    weekday: int | None = None


def _weekday(text: str) -> int | None:
    key = _key(text)
    if len(key) < 3:
        return None
    key = "wed" if key == "weds" else key
    return next((index for index, name in enumerate(_WEEKDAY_NAMES) if name.startswith(key)), None)


def _full_year(text: str | None) -> int | None:
    if not text:
        return None
    return int(text) + 2000 if len(text) == 2 else int(text)


def _custom_date(line: _Line, date_format: str) -> _DayCell | None:
    """Find a date in a user supplied strptime format."""
    texts = [word.text.strip(",") for word in line.words]
    has_year = any(token in date_format for token in ("%Y", "%y", "%c", "%x", "%G"))
    for start in range(len(texts)):
        for end in range(len(texts), start, -1):
            text = " ".join(texts[start:end])
            try:
                # Without a year strptime assumes 1900, which rejects 29 February.
                value = (
                    datetime.strptime(text, date_format)
                    if has_year
                    else datetime.strptime(f"2024 {text}", f"%Y {date_format}")
                )
            except ValueError:
                continue
            has_month = any(token in date_format for token in ("%m", "%b", "%B", "%c", "%x"))
            return _DayCell(value.day, value.month if has_month else None, value.year if has_year else None)
    return None


def _numeric_dates(block: _Block) -> list[_DayCell] | None:
    """Read dates such as 2026-12-01, 01/12/2026 or 01/12."""
    found: list[tuple[int, int, int | None] | None] = []
    iso = False
    for line in block.lines:
        if match := ISO_DATE_RE.search(line.text):
            iso = True
            found.append((int(match.group(3)), int(match.group(2)), int(match.group(1))))
        elif match := NUMERIC_DATE_RE.search(line.text):
            found.append((int(match.group(1)), int(match.group(3)), _full_year(match.group(4))))
        else:
            found.append(None)
    values = [value for value in found if value]
    if len(values) < len(found) * 0.8:
        return None
    # Day first, unless the second number is the one that changes daily.
    if not iso and len({value[0] for value in values}) < len({value[1] for value in values}):
        found = [(value[1], value[0], value[2]) if value else None for value in found]
    return [_DayCell(*value) if value and 1 <= value[1] <= 12 else _DayCell() for value in found]


def _day_cells(block: _Block, date_format: str | None) -> list[tuple[float, list[_DayCell]]]:
    """Read the date information of every row, as scored alternatives."""
    weekdays = [
        next((day for word in line.words if (day := _weekday(word.text)) is not None), None) for line in block.lines
    ]
    cells: list[_DayCell] | None = None
    if date_format:
        custom = [_custom_date(line, date_format) for line in block.lines]
        if any(custom):
            cells = [cell or _DayCell() for cell in custom]
    if cells is None:
        cells = _numeric_dates(block)
    options = [(0.0, cells)] if cells is not None else _day_numbers(block)
    for _, option in options:
        for cell, weekday in zip(option, weekdays, strict=True):
            cell.weekday = weekday
    return options


def _day_numbers(block: _Block) -> list[tuple[float, list[_DayCell]]]:
    """Score the columns of day numbers by how likely they are Gregorian dates."""
    cells = [_DayCell() for _ in block.lines]
    # (row, day, x, printed beside a month name)
    numbers: list[tuple[int, int, float, bool]] = []
    for row, line in enumerate(block.lines):
        tokens = [
            word.part(*match.span()) for word in line.words for match in re.finditer(r"[^\W\d_]+|\d+", word.text)
        ]
        months = [MONTHS.get(token.text.lower()) for token in tokens]
        cells[row].month = next((month for month in months if month), None)
        for index, token in enumerate(tokens):
            if token.text.isdigit():
                if YEAR_RE.fullmatch(token.text):
                    cells[row].year = int(token.text)
                elif len(token.text) <= 2 and 1 <= int(token.text) <= 31:
                    beside_month = any(months[max(0, index - 1) : index + 2])
                    numbers.append((row, int(token.text), token.x, beside_month))
    if not numbers:
        return [(0.0, cells)]

    size = median(clock.word.x1 - clock.word.x0 for line in block.lines for clock in line.clocks)
    columns: list[list[tuple[int, int, float, bool]]] = []
    for number in sorted(numbers, key=lambda number: number[2]):
        if columns and number[2] - columns[-1][-1][2] <= size * 0.35:
            columns[-1].append(number)
        else:
            columns.append([number])

    headings = [word for line in block.headings[-4:] for word in line.words]

    def score(column: list[tuple[int, int, float, bool]]) -> float:
        by_row = {row: day for row, day, _, _ in column}
        rows = sorted(by_row)
        steps = [
            by_row[right] - by_row[left] == right - left or by_row[right] == 1
            for left, right in zip(rows, rows[1:], strict=False)
        ]
        total = 3 * len(rows) / len(block.lines)
        total += 3 * (sum(steps) / len(steps) if steps else 0)
        total += 4 * sum(beside for *_, beside in column) / len(column)
        days = [by_row[row] for row in rows]
        total += 1 if days[0] == 1 and days == sorted(days) else 0
        x = mean(number[2] for number in column)
        above = [_key(word.text) for word in headings if word.x0 - size * 0.3 <= x <= word.x1 + size * 0.3]
        if any(key in MONTHS or key in ("date", "day", "gregorian") for key in above):
            total += 2
        if any(key.startswith(tuple(_HIJRI_HEADINGS)) for key in above):
            total -= 3
        return total

    options = []
    for column in columns:
        option = [replace(cell) for cell in cells]
        for row, day, _, _ in column:
            option[row].day = day
        # "March 1" pushes the number out of its column; take it if it fits.
        for row, day, _, _ in numbers:
            before = option[row - 1].day if row else None
            after = option[row + 1].day if row + 1 < len(option) else None
            if option[row].day is None and (day - 1 == before or day + 1 == after):
                option[row].day = day
        options.append((score(column), option))
    return options


def _periods(text: str) -> list[tuple[int | None, int]]:
    """Find (year, month) mentions in heading text, in reading order."""
    tokens: list[tuple[str, int]] = []
    for match in re.finditer(r"[A-Za-z]+|\d+", text):
        word = match.group()
        # "may" is also an ordinary word, so months must be capitalised.
        if word[0].isupper() and word.lower() in MONTHS:
            tokens.append(("month", MONTHS[word.lower()]))
        elif YEAR_RE.fullmatch(word):
            tokens.append(("year", int(word)))
    years = [(index, value) for index, (kind, value) in enumerate(tokens) if kind == "year"]
    found: list[tuple[int | None, int]] = []
    for index, (kind, value) in enumerate(tokens):
        if kind != "month":
            continue
        after = next((year for position, year in years if position > index), None)
        before = next((year for position, year in reversed(years) if position < index), None)
        # "Dec 2025 - Jan 2026" and "2026 December" both name the year nearby,
        # while in "December / January 2026" December belongs to the year before.
        year = after or before
        following = tokens[index + 1] if index + 1 < len(tokens) else ("", 0)
        if year and following[0] == "month" and following[1] < value and after:
            year -= 1
        period = (year, value)
        if period not in found:
            found.append(period)
    return found


def _dates(cells: list[_DayCell], year: int | None, month: int | None) -> list[date | None]:
    """Turn day numbers into dates, rolling over into the next month."""
    result: list[date | None] = []
    previous: int | None = None
    for cell in cells:
        if cell.day is None:
            result.append(None)
            continue
        if cell.month:
            if month and cell.month < month and year and not cell.year:
                year += 1
            month = cell.month
        elif month and previous and cell.day < previous - 20:
            month += 1
            if month > 12:
                month = 1
                year = year + 1 if year else None
        year = cell.year or year
        previous = cell.day
        try:
            result.append(date(year, month, cell.day) if year and month else None)
        except ValueError:
            result.append(None)
    return result


def _weekday_score(cells: list[_DayCell], days: list[date | None]) -> int:
    """Count rows whose printed weekday agrees with the date, minus mismatches."""
    return sum(
        (-1 if day is None else 0 if cell.weekday is None else 1 if day.weekday() == cell.weekday else -1)
        for cell, day in zip(cells, days, strict=True)
        if cell.day is not None
    )


def _resolve_dates(
    block: _Block, cells: list[_DayCell], year: int | None, month: int | None, previous: date | None
) -> tuple[int, list[date | None]]:
    """Date the rows of a block using its heading, weekdays or the previous block."""
    periods = _periods("\n".join(line.text for line in block.headings)) or _periods(block.page_text)
    if month:
        periods = [(next((found for found, named in periods if named == month), None), month)]
    elif not periods and previous:
        first = next((cell.day for cell in cells if cell.day), 1)
        following = previous if first > previous.day else previous.replace(day=1) + timedelta(days=32)
        periods = [(following.year, following.month)]
    if not periods:
        own_month = next((cell.month for cell in cells if cell.month), None)
        periods = [(None, own_month)]  # type: ignore[list-item]

    heading_years = [int(found) for found in YEAR_RE.findall(block.page_text)]
    today = date.today()
    options: list[tuple[int, list[date | None]]] = []
    for heading_year, heading_month in periods:
        known = year or heading_year or (heading_years[0] if heading_years else None)
        # A first row naming its month starts there, whatever the heading says.
        # Months named further down ("March 1") only apply from that row on.
        start_month = next((cell.month for cell in cells if cell.day), None) or heading_month
        if known or any(cell.year for cell in cells):
            days = _dates(cells, known, start_month)
            options.append((_weekday_score(cells, days), days))
            continue
        # No year anywhere: accept the closest year whose weekdays fit.
        for candidate in sorted(range(today.year - 5, today.year + 6), key=lambda value: abs(value - today.year)):
            days = _dates(cells, candidate, start_month)
            score = _weekday_score(cells, days)
            if score >= 3:
                options.append((score, days))
    if not options:
        return -len(cells), [None] * len(cells)
    return max(options, key=lambda option: option[0])


# --------------------------------------------------------------------------- #
# Putting it together


def month_number(value: str | int | None) -> int | None:
    """Convert a month number or English name to an integer."""
    if value in (None, ""):
        return None
    text = str(value).strip().lower()
    month = int(text) if text.isdecimal() else MONTHS.get(text)
    if month is None or not 1 <= month <= 12:
        raise ValueError(f"Invalid month: {value!r}")
    return month


def read_words(pdf_path: Path) -> list[list[Word]]:
    """Read the words of every page."""
    # Imported here so importing this module stays cheap in Home Assistant.
    import pdfplumber

    pages = []
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            pages.append(
                [
                    Word(word["text"], word["x0"], word["x1"], word["top"], word["bottom"])
                    for word in page.extract_words(x_tolerance=2, y_tolerance=3)
                ]
            )
            page.close()
    return pages


def extract_timetable(
    pdf_path: Path,
    year: int | None = None,
    month: int | None = None,
    date_format: str | None = None,
    columns: Mapping[str, int] | None = None,
) -> Timetable:
    """Extract a prayer timetable from a PDF.

    ``columns`` overrides the detected column for each prayer.
    """
    if not pdf_path.is_file():
        raise FileNotFoundError(pdf_path)
    return parse_pages(read_words(pdf_path), year, month, date_format, columns)


def parse_pages(
    pages: Sequence[Sequence[Word]],
    year: int | None = None,
    month: int | None = None,
    date_format: str | None = None,
    columns: Mapping[str, int] | None = None,
) -> Timetable:
    """Extract a prayer timetable from positioned words."""
    if not any(pages):
        raise TimetableError("no_text", "The PDF contains no text; it is probably a scan or an image")
    blocks = _blocks(pages)
    if not blocks:
        raise TimetableError("cannot_parse", "No rows with a day and prayer times were found")

    rows: dict[date, PrayerRow] = {}
    shown: list[Column] = []
    used: dict[str, int] = {}
    carried = 0
    undated = 0
    wrong_weekday = 0
    last_mapping: dict[str, int] = {}
    last_count = 0
    last_day: date | None = None

    for block in blocks:
        mapping, labels = _map_columns(block)
        if columns:
            mapping = dict(columns)
            if any(index not in range(len(labels)) for index in mapping.values()):
                raise TimetableError("columns_changed", "The chosen columns do not exist in this PDF")
        elif not mapping and len(labels) == last_count:
            # Continuation page without its own heading.
            mapping = last_mapping
        if not shown:
            shown = [
                Column(label, tuple(str(cells[index]) for cells in block.cells if index in cells)[:3])
                for index, label in enumerate(labels)
            ]
            used = mapping

        # Let the printed weekdays settle which number column is the date.
        attempts = []
        for score, option in _day_cells(block, date_format):
            fit, dates = _resolve_dates(block, option, year, month if last_day is None else None, last_day)
            attempts.append((score + 5 * fit / len(dates), option, dates))
        _, cells, days = max(attempts, key=lambda attempt: attempt[0])
        dated = [day for day in days if day]
        undated += len(days) - len(dated)
        last_day = dated[-1] if dated else last_day
        wrong_weekday += sum(
            day is not None and cell.weekday is not None and cell.weekday != day.weekday()
            for cell, day in zip(cells, days, strict=True)
        )
        if not mapping:
            continue
        last_mapping, last_count = mapping, len(labels)

        filled = {}
        for prayer in PRAYERS:
            values = [row.get(mapping[prayer]) for row in block.cells]
            # Timetables often print a congregation time only when it changes.
            current = next((value for value in values if value), None)
            complete = []
            for value in values:
                carried += value is None
                current = value or current
                complete.append(current)
            filled[prayer] = complete
        for index, day in enumerate(days):
            if day is None or any(filled[prayer][index] is None for prayer in PRAYERS):
                continue
            rows.setdefault(
                day,
                PrayerRow(day, *(_to_time(filled[prayer][index], prayer, block.is_24_hour) for prayer in PRAYERS)),
            )

    if last_day is None:
        raise TimetableError("period_unknown", "Could not tell which month and year the timetable is for")

    ordered = [rows[day] for day in sorted(rows)]
    warnings = []
    if ordered:
        warnings = _warnings(ordered, carried, undated, wrong_weekday)
    _LOGGER.debug("Parsed %d rows with columns %s: %s", len(ordered), used, warnings)
    return Timetable(ordered, shown, used if ordered else {}, warnings)


def _warnings(rows: list[PrayerRow], carried: int, undated: int, wrong_weekday: int) -> list[str]:
    """Describe anything about the result worth a second look."""
    warnings = []
    if wrong_weekday:
        warnings.append(f"{wrong_weekday} rows show a different weekday than their date; check the month and year.")
    if undated:
        warnings.append(f"{undated} rows were skipped because their date could not be read.")
    missing = (rows[-1].day - rows[0].day).days + 1 - len(rows)
    if missing:
        warnings.append(f"{missing} days are missing between the first and last date.")
    if carried:
        warnings.append(f"{carried} blank times were filled in from the day before.")
    disordered = [
        row.day.isoformat()
        for row in rows
        if (values := [_minutes(getattr(row, prayer), prayer) for prayer in PRAYERS]) != sorted(values)
    ]
    if disordered:
        listed = ", ".join(disordered[:3]) + (", …" if len(disordered) > 3 else "")
        warnings.append(f"Prayers are not in chronological order on {listed}.")
    return warnings


def write_csv(rows: Sequence[PrayerRow], output_path: Path) -> None:
    """Write extracted prayer rows to CSV."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8") as output_file:
        writer = csv.writer(output_file)
        writer.writerow(("date", *PRAYERS))
        for row in rows:
            writer.writerow((row.day.isoformat(), *(f"{getattr(row, prayer):%H:%M}" for prayer in PRAYERS)))

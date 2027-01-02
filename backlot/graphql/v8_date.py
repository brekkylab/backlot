"""The instant V8's ``new Date()`` reads a string as.

An ISO 8601 string is read as written. Any other goes to V8's legacy reader, which takes numbers,
month names, times and zones in many orders and skips parentheses, most punctuation and any word
ahead of the first number. Both are written from what Node 18, 20, 22 and 24 answer, which agree.
A string that names no zone is read in UTC, as Node reads it under ``TZ=UTC``.
"""

from __future__ import annotations

import datetime as _dt
import re

from backlot.graphql.body import JS_SPACE

_LAST_MS = 8_640_000_000_000_000  # either side of 1970, the last instant a JavaScript date holds
# JavaScript's white space but the line and paragraph separators, which V8 reads as part of a word.
_SPACE = re.compile(rf"(?![\u2028\u2029])[{JS_SPACE}]")

# An ISO 8601 date, each number of it a whole run of digits, and what may follow it to the end.
_ISO_DATE = re.compile(
    r"(?!-000000)([+-][0-9]{6}|[0-9]{4})(?![0-9])"
    r"(?:-(0[1-9]|1[0-2])(?![0-9])(?:-(0[1-9]|[12][0-9]|3[01])(?![0-9]))?)?"
)
_ISO_TIME = re.compile(
    r"(?:[Tt]([01][0-9]|2[0-3]|24(?=:00(?::00(?:\.0+)?)?(?:[Zz+-]|\Z))):([0-5][0-9])"
    r"(?::([0-5][0-9])(?:\.([0-9]+))?)?"
    r"(?:[Zz]|([+-])([01][0-9]|2[0-3]):?([0-5][0-9]))?)?"
)
# Digits, a word (a run of characters from "A" on), or one other character.
_TOKEN = re.compile(r"[0-9]+|[^\x00-@]+|.", re.DOTALL)
_MONTHS = {
    name: number
    for number, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1
    )
}
_ZONES = {"z": 0, "ut": 0, "utc": 0, "gmt": 0, "est": -5, "edt": -4, "cst": -6, "cdt": -5}
_ZONES |= {"mst": -7, "mdt": -6, "pst": -8, "pdt": -7}


def parse(text: str) -> int | None:
    """Milliseconds since 1970, or None where ``new Date(text)`` is an Invalid Date."""
    text = text.partition("\0")[0]
    date = _ISO_DATE.match(text)
    if not date:
        return _legacy(text.removeprefix("-000000"), [])
    numbers = [int(n) for n in date.groups() if n]
    time = _ISO_TIME.fullmatch(text, date.end())
    if not time:
        rest = text[date.end() :]
        return _legacy(rest.removeprefix("-") if len(numbers) < 3 else rest, numbers)
    hour, minute, second, fraction, sign, off_hour, off_minute = time.groups()
    offset = (int(off_hour or 0) * 60 + int(off_minute or 0)) * 60
    return _millis(
        _padded(numbers, 3, 1),
        (int(hour or 0), int(minute or 0), int(second or 0), _fraction(fraction or "0")),
        -offset if sign == "-" else offset,
    )


def _legacy(text: str, numbers: list[int]) -> int | None:
    """What the legacy reader makes of ``text`` after an ISO date that gave ``numbers``."""
    tokens = _tokens(text)
    time = []
    month = half = sign = zone_hour = zone_minute = None
    read_number = bool(numbers)
    i = 0
    while token := tokens[i]:
        i += 1
        if _is_number(token):
            read_number = True
            n = _number(token)
            expected = len(time) in (1, 2) and n < 60 or len(time) == 3 and n < 1000
            if tokens[i] == ":":
                i += 1
                if tokens[i] == ":":
                    i += 1
                    if time:
                        return None
                    time = [n, 0]
                elif len(time) == 4:
                    return None
                else:
                    time.append(n)
                    i += tokens[i] == "."
            elif tokens[i] == "." and expected:
                fraction = tokens[i + 1]
                if not _is_number(fraction):
                    return None
                i += 2
                time = _padded([*time, n, _fraction(fraction)][:4], 4, 0)
            elif zone_hour is not None and zone_minute is None and n < 60:
                zone_minute = n
            elif expected:
                time = _padded([*time, n], 4, 0)
                if tokens[i] not in "+Z-z ":
                    return None
            elif len(numbers) == 3:
                return None
            else:
                numbers.append(n)
                i += tokens[i] == "."
                i += tokens[i] == "-"
        elif token[0] >= "A":
            word = token.lower()
            if word in ("am", "pm") and time:
                half = 12 * (word == "pm")
            elif word[:3] in _MONTHS:
                month = _MONTHS[word[:3]]
                i += tokens[i] == "-"
            elif word in _ZONES and read_number:
                sign = -1 if _ZONES[word] < 0 else 1
                zone_hour, zone_minute = abs(_ZONES[word]), 0
            elif read_number or _is_number(tokens[i]):
                return None
        elif token in "+-" and (time or zone_hour == zone_minute == 0):
            sign = -1 if token == "-" else 1
            digits = tokens[i] if _is_number(tokens[i]) else ""
            i += bool(digits)
            read_number = True
            n = _number(digits)
            if tokens[i] == ":":
                zone_hour, zone_minute = n, None
            elif len(digits) in (1, 2):
                zone_hour, zone_minute = n, 0
            elif len(digits) in (3, 4):
                zone_hour, zone_minute = divmod(n, 100)
            else:
                return None
        elif token in "+-)" and read_number:
            return None
    if not numbers:
        return None
    first, second, third = _padded(numbers, 3, 1)
    if month is not None:
        day, year = (first, second) if 1 <= first <= 31 else (second, first)
    elif 1 <= first <= 31:
        month, day, year = first, second, third
    else:
        year, month, day = first, second, third
    if 0 <= year < 100:
        year += 2000 if year < 50 else 1900
    hour, minute, second, ms = _padded(time, 4, 0)
    if half is not None:
        if hour > 12:
            return None
        hour = hour % 12 + half
    in_day = hour < 24 and minute < 60 and second < 60 and ms < 1000
    if not in_day and (hour, minute, second, ms) != (24, 0, 0, 0):
        return None
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    # V8 keeps the offset's seconds in 32 bits and refuses one past a signed 32-bit integer.
    offset = ((zone_hour or 0) * 60 + (zone_minute or 0)) * 60 % 2**32
    if offset >= 2**31:
        return None
    return _millis((year, month, day), (hour, minute, second, ms), offset * (sign or 1))


def _tokens(text: str) -> list[str]:
    """``text``'s tokens and a closing ``""``, each parenthesis and what it holds as one ``(``."""
    tokens, depth = [], 0
    for token in _TOKEN.findall(_SPACE.sub(" ", text)):
        if token == "(":
            depth += 1
            if depth > 1:
                continue
        elif depth:
            depth -= token == ")"
            continue
        tokens.append(token)
    return [*tokens, ""]


def _is_number(token: str) -> bool:
    return "0" <= token[:1] <= "9"


def _padded(values: list[int], length: int, filler: int) -> list[int]:
    return values + [filler] * (length - len(values))


def _number(digits: str) -> int:
    return int(digits.lstrip("0")[:9] or "0")


def _fraction(digits: str) -> int:
    return _number(digits) * 1000 // 10 ** min(len(digits), 9)


def _millis(date, time, offset: int) -> int | None:
    """``offset`` is in seconds east of UTC. A day past its month's last runs into the next."""
    (year, month, day), (hour, minute, second, ms) = date, time
    # The Gregorian calendar repeats every 400 years of 146097 days; Python's stops at year 9999.
    cycles, year = divmod(year, 400)
    days = _dt.date(2000 + year, month, 1).toordinal() - _dt.date(1970, 1, 1).toordinal() + day - 1
    days += (cycles - 5) * 146097
    ms += (((days * 24 + hour) * 60 + minute) * 60 + second - offset) * 1000
    return ms if abs(ms) <= _LAST_MS else None

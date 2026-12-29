"""A Google Doc, as the importer, the store and the Docs routes all hold it.

Outside the router for the reason `gsheets` is: the importer is the other caller.

A body is stored as real serves `body.content` with every `startIndex` and `endIndex` left out, and
:func:`indexed` puts them back at read time, so the stored form is the vendor's own. A document
that states no structure is stored as nothing and read through :func:`from_prose`, until its first
write stores that reading (:class:`Document`).

Measured against the live Docs v1 API on 2026-10-26, as a Workspace member on documents it owns and
as a second account on the Docs it can read.
"""

from __future__ import annotations

import copy
import itertools
import json
import re
import unicodedata
import warnings
from collections.abc import Iterable, Iterator
from pathlib import Path

# `regex` asks `locale.getpreferredencoding()` as it compiles each new pattern, which warns under
# UTF-8 mode; the encoding it reads plays no part in a `str` pattern.
warnings.filterwarnings("ignore", category=EncodingWarning, module="regex._main")
import regex  # noqa: E402

from backlot import synth

# `documentStyle`, `namedStyles` and the first section break's `sectionStyle` of a document
# `documents.create` makes for a Workspace member whose account is in English. Of 43 Docs read,
# 42 had these `namedStyles`, and 37 differed from this `documentStyle` in an A4 `pageSize` alone.
_DEFAULTS = json.loads(
    (Path(__file__).parent / "data" / "gdocs_defaults.json").read_text(encoding="utf-8")
)

# `TextStyle`'s members in the order real serves them, in `namedStyles` and in every run read.
TEXT_STYLE_ORDER = (
    "bold",
    "italic",
    "underline",
    "strikethrough",
    "smallCaps",
    "backgroundColor",
    "foregroundColor",
    "fontSize",
    "weightedFontFamily",
    "baselineOffset",
    "link",
)

# `ParagraphStyle`'s members in the order real serves them: measured 2026-11-03 on a paragraph
# given every member in one `updateParagraphStyle`.
PARAGRAPH_STYLE_ORDER = (
    "headingId",
    "namedStyleType",
    "alignment",
    "lineSpacing",
    "direction",
    "spacingMode",
    "spaceAbove",
    "spaceBelow",
    "borderBetween",
    "borderTop",
    "borderBottom",
    "borderLeft",
    "borderRight",
    "indentFirstLine",
    "indentStart",
    "indentEnd",
    "keepLinesTogether",
    "keepWithNext",
    "avoidWidowAndOrphan",
    "shading",
    "pageBreakBefore",
)

# The members of a table's `TableRowStyle`, a column's `TableColumnProperties` and a cell's
# `TableCellStyle` in the order real serves them, measured 2026-11-09 on each member set.
ROW_STYLE_ORDER = ("minRowHeight", "tableHeader", "preventOverflow")
COLUMN_PROPERTIES_ORDER = ("widthType", "width")
CELL_STYLE_ORDER = (
    "rowSpan",
    "columnSpan",
    "backgroundColor",
    "borderLeft",
    "borderRight",
    "borderTop",
    "borderBottom",
    "paddingLeft",
    "paddingRight",
    "paddingTop",
    "paddingBottom",
    "contentAlignment",
)


# Each border of a cell, the step to the cell across it and that cell's border on the same edge.
_FACING = {
    "borderLeft": (0, -1, "borderRight"),
    "borderRight": (0, 1, "borderLeft"),
    "borderTop": (-1, 0, "borderBottom"),
    "borderBottom": (1, 0, "borderTop"),
}


def restate(style: dict, stated: dict, order: tuple[str, ...]) -> None:
    """``stated``'s members set on ``style`` in place, each one None taken off, and the members
    put in ``order``."""
    for key, value in stated.items():
        if value is None:
            style.pop(key, None)
        else:
            style[key] = value
    ordered = {k: style[k] for k in order if k in style}
    style.clear()
    style.update(ordered)


# The characters `insertText` strips from what it inserts: U+0000-U+0008, U+000C-U+001F (`\r`
# among them) and U+E000-U+F8FF. A tab, `\x0b`, `\x7f`, U+2028 and a character past the BMP stay.
STRIPPED = re.compile("[\x00-\x08\x0c-\x1f\ue000-\uf8ff]")

# The characters `insertText` refuses with a 500, U+FDD0-U+FDEF, keeping U+FDCF and U+FDF0 beside
# them; a `.txt` holding one fails its conversion to a Doc as well, and Drive keeps an unconverted
# `.txt` holding U+FDD0 and U+FDEF byte for byte.
UNWRITABLE = re.compile("[\ufdd0-\ufdef]")

# The colour a link gives its run, through the editor or `updateTextStyle` alike.
_LINK_COLOR = {"color": {"rgbColor": {"red": 0.06666667, "green": 0.33333334, "blue": 0.8}}}

# The characters `replaceAllText` reads a footnote reference and a page break as: measured
# 2026-11-02, a regular expression's class found U+001B where a reference stood and U+000C where a
# page break did, `.` matched either, and `xy` did not match across one. Both are characters
# `insertText` strips, so no text holds them, and here each stands for its element in a body.
FOOTNOTE = "\x1b"
PAGE_BREAK = "\x0c"
_ELEMENTS = FOOTNOTE + PAGE_BREAK

# The index a table takes at its start, at each row's and each cell's start, and at its end, which
# stand in a body as these characters: measured 2026-11-03, a 2x2 table of empty cells took 12
# indices, its first cell's paragraph starting three after the table and the paragraph after it
# one after its last cell. `replaceAllText` reads none of them (`Body.find`), and no text holds
# them (`STRIPPED`).
TABLE, ROW, CELL, TABLE_END = "\x10", "\x12", "\x1c", "\x11"
# A section break after the body's first, which stands between two paragraphs and takes one index:
# measured 2026-11-09, `insertSectionBreak` at 2 of `ab` left `a\n` at 1, the break at 3 and `b\n`
# at 4. An insert at it is refused as one at a table's start, and no text holds it (`STRIPPED`).
SECTION = "\x13"
_TABLE = TABLE + ROW + CELL + TABLE_END
_STRUCTURE = _TABLE + SECTION
# What a paragraph's first character follows: a newline, or a table's start, row, cell or end.
_BOUNDARY = "\n" + _STRUCTURE

# A footnote's run style, as `createFootnote` makes one and the editor writes into it: measured
# 2026-11-02, its content opens with a space and every run is 10 PT.
_FOOTNOTE_TEXT = {"fontSize": {"magnitude": 10, "unit": "PT"}}


# `DocumentStyle`'s and `SectionStyle`'s members in the order real serves them: measured
# 2026-10-26 on a blank Doc, and 2026-11-09 on each member a write sets.
DOCUMENT_STYLE_ORDER = (
    "background",
    "defaultHeaderId",
    "defaultFooterId",
    "evenPageHeaderId",
    "evenPageFooterId",
    "firstPageHeaderId",
    "firstPageFooterId",
    "useFirstPageHeaderFooter",
    "useEvenPageHeaderFooter",
    "pageNumberStart",
    "marginTop",
    "marginBottom",
    "marginRight",
    "marginLeft",
    "pageSize",
    "marginHeader",
    "marginFooter",
    "useCustomHeaderFooterMargins",
    "flipPageOrientation",
    "documentFormat",
)
SECTION_STYLE_ORDER = (
    "columnProperties",
    "columnSeparatorStyle",
    "contentDirection",
    "marginTop",
    "marginBottom",
    "marginRight",
    "marginLeft",
    "marginHeader",
    "marginFooter",
    "sectionType",
    "defaultHeaderId",
    "defaultFooterId",
    "firstPageHeaderId",
    "firstPageFooterId",
    "evenPageHeaderId",
    "evenPageFooterId",
    "useFirstPageHeaderFooter",
    "pageNumberStart",
    "flipPageOrientation",
)


def document_style(
    header: str | None = None, footer: str | None = None, stored: dict | None = None
) -> dict:
    """A tab's `documentStyle`: what a write stored (`Document.document_style`), else the
    defaults, with its header's and footer's ids, where real serves them (measured 2026-10-26 and
    2026-11-02)."""
    style = copy.deepcopy(stored or _DEFAULTS["documentStyle"])
    ids = {k: v for k, v in (("defaultHeaderId", header), ("defaultFooterId", footer)) if v}
    style |= ids
    return {k: style[k] for k in DOCUMENT_STYLE_ORDER if k in style}


def named_styles() -> dict:
    return copy.deepcopy(_DEFAULTS["namedStyles"])


def _cell_paragraph_style(named: str) -> dict:
    """The `paragraphStyle` of a paragraph of ``named`` style in a cell `insertTable` made: measured
    2026-11-03, each member stated, those normal text leaves at zero or false among them, and a
    cell made a heading kept only those normal text gives otherwise (`_left`)."""
    style = copy.deepcopy(_DEFAULTS["table"]["paragraphStyle"])
    if named != "NORMAL_TEXT":
        style = _left(style, "NORMAL_TEXT")
    return style | {"namedStyleType": named}


def new_table(rows: int, columns: int, cells: list[list[list[dict]]] | None = None) -> dict:
    """A table as `insertTable` makes one, ``rows`` by ``columns``, each cell holding one empty
    paragraph or the content ``cells`` gives it: measured 2026-11-03, every column evenly
    distributed, every row of no minimum height and every cell padded 5 PT, top-aligned."""
    made = _DEFAULTS["table"]

    def cell(r: int, c: int) -> dict:
        content = (
            cells[r][c] if cells else [_paragraph([], {}, _cell_paragraph_style("NORMAL_TEXT"))]
        )
        return {"content": content, "tableCellStyle": copy.deepcopy(made["tableCellStyle"])}

    return {
        "table": {
            "tableRows": [
                {
                    "tableCells": [cell(r, c) for c in range(columns)],
                    "tableRowStyle": copy.deepcopy(made["tableRowStyle"]),
                }
                for r in range(rows)
            ],
            "tableStyle": {
                "tableColumnProperties": [
                    copy.deepcopy(made["tableColumnProperties"]) for _ in range(columns)
                ]
            },
        }
    }


def paragraphs_of(content: list[dict]) -> Iterator[dict]:
    """Each paragraph of stored content in order, those in a table's cells where the table stands,
    row by row."""
    for el in content:
        if "paragraph" in el:
            yield el["paragraph"]
        elif "table" in el:
            for row in el["table"]["tableRows"]:
                for cell in row["tableCells"]:
                    yield from paragraphs_of(cell["content"])


def utf16_len(text: str) -> int:
    """Length in UTF-16 code units, the unit every index counts in: a character outside the BMP
    is two, and each half of one a style split (`Body.cut`) one."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _paired(text: str) -> str:
    """``text`` with each half of a character outside the BMP that stands beside its other half
    joined to it again."""
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")


_HALF = re.compile("[\ud800-\udfff]")


def _served_text(text: str) -> str:
    """A run's text as real serves it: measured 2026-11-03, a character outside the BMP that a
    style's edge split was served as `?` in each of the two runs, one index each."""
    return _HALF.sub("?", _paired(text))


# A run's members a write took off it, kept with its style under a name no `TextStyle` has, and
# left out wherever the style is served (`shown`). Measured 2026-11-03: a run whose bold was set
# and then taken off was served unstyled and kept apart from the unstyled text either side of it
# through a later style; an insert after it joined it and a delete beside it did not join across
# it; and `bold: false` set on text that was never bold changed nothing.
CLEARED = "cleared"
# The weight a run was given where bold serves it as another (`_weighed`), kept and left out of
# what is served as `CLEARED` is.
STATED_WEIGHT = "statedWeight"


def shown(style: dict) -> dict:
    if CLEARED in style or STATED_WEIGHT in style:
        return {k: v for k, v in style.items() if k not in (CLEARED, STATED_WEIGHT)}
    return style


def text_style(marks: dict) -> dict:
    """A corpus run's marks as the `TextStyle` real serves for them. A false mark is no mark."""
    style = {k: True for k in ("bold", "italic", "underline", "strikethrough") if marks.get(k)}
    if marks.get("link"):
        style["underline"] = True
        style["foregroundColor"] = copy.deepcopy(_LINK_COLOR)
        style["link"] = {"url": marks["link"]}
    return {k: style[k] for k in TEXT_STYLE_ORDER if k in style}


def _newline_style(marks: dict) -> dict:
    """The style of a paragraph's newline, which takes its last run's: a run styled up to the end
    of its paragraph styles the newline too, except for the link, which stops before it along with
    the underline and colour it brought. An underline the run states itself stays."""
    return text_style({k: v for k, v in marks.items() if k != "link"})


def _base36(seed: str) -> str:
    n = synth.hnum(seed, length=16)
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    for _ in range(12):
        n, r = divmod(n, 36)
        out += digits[r]
    return out


def heading_id(file_id: str, ordinal: int | str) -> str:
    """A heading paragraph's `headingId`: ``h.`` and twelve base-36 characters, the length 262 of
    281 measured ids have (the rest are one or two shorter). Real gave one to every TITLE,
    SUBTITLE and HEADING_n paragraph in all but one Doc read, and none to NORMAL_TEXT."""
    return "h." + _base36(f"{file_id}\0{ordinal}")


def segment_id(file_id: str, seed: str) -> str:
    """A header's, footer's or footnote's id: ``kix.`` and twelve base-36 characters, as real's
    `createHeader`, `createFooter` and `createFootnote` answered (measured 2026-11-02; a few ids
    were one shorter)."""
    return "kix." + _base36(f"{file_id}\0kix\0{seed}")


def tab_id(file_id: str, seed: str) -> str:
    """A tab's id past the first, `t.0`: ``t.`` and twelve base-36 characters, as real's
    `addDocumentTab` answered (measured 2026-11-02; a few ids were one shorter)."""
    return "t." + _base36(f"{file_id}\0tab\0{seed}")


def _paragraph(
    runs: list[tuple[str, dict] | dict], newline: dict, pstyle: dict, hid: str | None = None
) -> dict:
    """One `paragraph` structural element, adjacent runs of one style merged as real merges them
    and the newline joined to the last run when its style matches. A run given as a dict is a
    footnote reference or a page break, an element of its own."""
    elements: list[dict] = []
    for run in [*runs, ("\n", newline)]:
        if isinstance(run, dict):
            elements.append(run)
            continue
        text, ts = run
        if not text:
            continue
        if elements and elements[-1].get("textRun", {}).get("textStyle") == ts:
            elements[-1]["textRun"]["content"] += text
        else:
            elements.append({"textRun": {"content": text, "textStyle": ts}})
    head = {"headingId": hid} if hid else {}
    return {"paragraph": {"elements": elements, "paragraphStyle": head | pstyle}}


def _paragraph_style(named: str, footnote: bool = False) -> dict:
    # measured 2026-11-02: every paragraph of a footnote has a `lineSpacing` of 100
    spacing = {"lineSpacing": 100} if footnote else {}
    return {"namedStyleType": named, **spacing, "direction": "LEFT_TO_RIGHT"}


def _section_break() -> dict:
    return {"sectionBreak": {"sectionStyle": copy.deepcopy(_DEFAULTS["sectionStyle"])}}


def blank_segment(footnote: bool = False) -> list[dict]:
    """A header or footer as `createHeader` and `createFooter` make it, one empty paragraph, or a
    footnote as `createFootnote` makes it (`_FOOTNOTE_TEXT`)."""
    if footnote:
        return [
            _paragraph(
                [(" ", dict(_FOOTNOTE_TEXT))],
                dict(_FOOTNOTE_TEXT),
                _paragraph_style("NORMAL_TEXT", footnote=True),
            )
        ]
    return [_paragraph([], {}, _paragraph_style("NORMAL_TEXT"))]


def _stated(
    file_id: str,
    paragraphs: list[dict],
    seed: str,
    notes: dict | None,
    lists: dict,
    footnote: bool = False,
    cell: bool = False,
) -> list[dict]:
    """A corpus's paragraphs as stored content, a heading's `headingId` drawn here, once, from
    ``seed`` and its position. A stated footnote is added to ``notes``, formatted as
    `_FOOTNOTE_TEXT`, and a stated list to ``lists`` (`_listed`). A stated table is `new_table`'s,
    its cells' paragraphs styled as a cell's are, and an empty paragraph comes before one that
    opens the content or follows another table, and after one that ends the content:
    `insertTable` puts a paragraph before a table, at another table's end as well, and no delete
    takes the newline before one or the last of a cell or segment (measured 2026-11-03)."""
    content = []
    for i, p in enumerate(paragraphs):
        if "table" in p:
            cells = [
                [
                    _stated(file_id, stated, f"{seed}{i}.{r}.{c}.", notes, lists, cell=True)
                    for c, stated in enumerate(row)
                ]
                for r, row in enumerate(p["table"])
            ]
            content.append(new_table(len(cells), len(cells[0]), cells))
            continue
        named = p.get("style") or "NORMAL_TEXT"
        stated = p["runs"] if "runs" in p else [{"text": p.get("text", "")}]
        if footnote and i == 0:
            stated = [{"text": " "}, *stated]
        runs: list[tuple[str, dict] | dict] = []
        for j, r in enumerate(stated):
            ts = text_style(r) | (_FOOTNOTE_TEXT if footnote else {})
            ts = {k: ts[k] for k in TEXT_STYLE_ORDER if k in ts}
            if "footnote" in r:
                fid = segment_id(file_id, f"{seed}{i}.{j}")
                notes[fid] = _stated(file_id, r["footnote"], f"{seed}{i}.{j}.", None, lists, True)
                runs.append({"footnoteReference": {"footnoteId": fid, "textStyle": ts}})
            elif r.get("pageBreak"):
                runs.append({"pageBreak": {"textStyle": ts}})
            else:
                runs.append((r["text"], ts))
        newline = _newline_style(stated[-1]) | (_FOOTNOTE_TEXT if footnote else {})
        newline = {k: newline[k] for k in TEXT_STYLE_ORDER if k in newline}
        hid = heading_id(file_id, f"{seed}{i}") if named != "NORMAL_TEXT" else None
        style = _cell_paragraph_style(named) if cell else _paragraph_style(named, footnote)
        content.append(_paragraph(runs, newline, style, hid))
    content = _listed(file_id, paragraphs, content, seed, lists)
    style = _cell_paragraph_style("NORMAL_TEXT") if cell else _paragraph_style("NORMAL_TEXT")
    out: list[dict] = []
    for el in content:
        if "table" in el and (not out or "table" in out[-1]):
            out.append(_paragraph([], {}, copy.deepcopy(style)))
        out.append(el)
    if "table" in out[-1]:
        out.append(_paragraph([], {}, copy.deepcopy(style)))
    return out


# The nesting levels of each `bulletPreset`, as `createParagraphBullets` made a list of it on
# 2026-11-03, in the enum's number order (measured, `1` was BULLET_DISC_CIRCLE_SQUARE and `15`
# NUMBERED_ZERODECIMAL_ALPHA_ROMAN).
PRESETS: dict[str, list[dict]] = json.loads(
    (Path(__file__).parent / "data" / "gdocs_lists.json").read_text(encoding="utf-8")
)


def _listed(
    file_id: str, paragraphs: list[dict], content: list[dict], seed: str, lists: dict
) -> list[dict]:
    """``content`` with each paragraph a corpus states in a list made an item of it, as
    `createParagraphBullets` makes one: consecutive paragraphs of one preset are one list, as the
    request joins a paragraph to the list before it of its preset, each indented as its level is
    and its bullet styled as its newline with `underline: false` (`Body.set_bullet`)."""
    before = None
    for i, (stated, el) in enumerate(zip(paragraphs, content)):
        listed = stated.get("list")
        if listed is None:
            before = None
            continue
        if before is None or before[0] != listed["preset"]:
            made = segment_id(file_id, f"{seed}list.{i}")
            lists[made] = {
                "listProperties": {"nestingLevels": copy.deepcopy(PRESETS[listed["preset"]])}
            }
            before = (listed["preset"], made)
        level = listed.get("level", 0)
        at = PRESETS[listed["preset"]][level]
        paragraph = el["paragraph"]
        style = paragraph["paragraphStyle"] | {
            "indentFirstLine": copy.deepcopy(at["indentFirstLine"]),
            "indentStart": copy.deepcopy(at["indentStart"]),
        }
        style.pop("spacingMode", None)
        newline = shown(paragraph["elements"][-1].get("textRun", {}).get("textStyle", {}))
        bullet = {"listId": before[1]} | ({"nestingLevel": level} if level else {})
        paragraph["paragraphStyle"] = {k: style[k] for k in PARAGRAPH_STYLE_ORDER if k in style}
        paragraph["bullet"] = bullet | {
            "textStyle": _ordered(newline | {"underline": False}, set())
        }
    return content


def from_paragraphs(
    file_id: str,
    paragraphs: list[dict],
    seed: str = "",
    notes: dict | None = None,
    lists: dict | None = None,
) -> list[dict]:
    """A corpus's `paragraphs` as a stored body: the section break every body opens with, then one
    `paragraph` per entry. A stated footnote is added to ``notes`` and a stated list to
    ``lists``."""
    return [
        _section_break(),
        *_stated(file_id, paragraphs, seed, notes, {} if lists is None else lists),
    ]


def from_text(text: str) -> list[dict]:
    """A document that states no structure: one unstyled paragraph per line of its text, read as
    `insertText` would write it, so without the characters it strips."""
    return [_section_break()] + [
        _paragraph([(STRIPPED.sub("", line), {})], {}, _paragraph_style("NORMAL_TEXT"))
        for line in text.split("\n")
    ]


# The emoji a tab icon may be: every sequence of Unicode's emoji-test.txt for Emoji 15.0, whatever
# its qualification, but `©`, `®` and `™` with or without U+FE0F, and without it `‼`, `⁉` and each
# arrow shown as text by default (one the list also holds with U+FE0F, `➡`). Measured 2026-11-02
# and 2026-11-03: Emoji 15.1's `🐦‍🔥`, 16.0's `🫩` and `🇨🇶`, unassigned pictographs, U+FE0F
# after an emoji shown as one by default (`⭐️`), a flag that is no RGI one and a ZWJ that ends a
# sequence were refused; 15.0's `🫨`, an unqualified `❤`, `1⃣` and `ℹ`, a skin tone alone, and
# arrows shown as emoji (`🏹`, `💘`, `🔄`) were taken.
_ICONS = frozenset(
    json.loads((Path(__file__).parent / "data" / "gdocs_icons.json").read_text(encoding="utf-8"))
)
_ICON_REFUSED = frozenset("\u00a9\u00ae\u2122")
_ICON_BARE = frozenset("\u203c\u2049")


def is_icon(text: str) -> bool:
    if text not in _ICONS or text[0] in _ICON_REFUSED:
        return False
    if len(text) > 1 or text + "\ufe0f" not in _ICONS:
        return True
    return text not in _ICON_BARE and "ARROW" not in unicodedata.name(text, "")


# --- a document: its tabs, and in each a body, a header, a footer and footnotes ------------------
#
# Stored as ``{"tabs": [tab, ...]}``, with ``"tabbed": true`` once the Doc has held more than one
# tab (`document_text`), each tab ``{"tabProperties": {tabId, title, iconEmoji?}, "untitled"?,
# "body": [...], "headers": {id: [...]}, "footers": {...}, "footnotes": {...}, "lists": {id: {...}},
# "namedRanges": [{namedRangeId, name, ranges}, ...], "childTabs": [...]}``, its contents as real
# serves them without indices or footnote numbers and its named ranges in the order they were
# made. A tab's index, parent and depth are its place in the tree, read where it is served.


def new_tab(
    tab_id: str, title: str, body: list[dict] | None = None, untitled: bool = False
) -> dict:
    """A tab holding ``body``, or the empty paragraph a blank Doc and `addDocumentTab` make:
    measured 2026-11-02, a new tab's `documentStyle`, `namedStyles` and section style are a blank
    Doc's. An ``untitled`` tab is the first of a blank Doc that has held no other, whose ``title``
    is only the one it shows."""
    return {
        "tabProperties": {"tabId": tab_id, "title": title},
        **({"untitled": True} if untitled else {}),
        "body": body if body is not None else from_text(""),
        "headers": {},
        "footers": {},
        "footnotes": {},
        "lists": {},
        "namedRanges": [],
        "childTabs": [],
    }


# The line breaks a tab title loses, each run of them to one space, and what a title blank once
# they have gone holds at most: the characters to U+0020.
_TITLE_BREAKS = re.compile("[\r\n\x0b\x0c\x85\u2028\u2029]+")
_TITLE_BLANK = "".join(map(chr, range(0x21)))


def tab_title(title: str) -> str | None:
    """A tab title as real stores it, or None for one that takes the default (`default_title`).
    Measured 2026-11-03: `a\r\nb` and `a\n\nb` were stored `a b` and `trail\n` was `trail `,
    while a tab, U+0000, U+001F, U+007F, U+00A0 and U+3000 were kept; `\t`, `\n`, U+0000, U+001F,
    U+0085 and ` \n ` alone each took the default, while U+00A0 alone did not."""
    stored = _TITLE_BREAKS.sub(" ", title)
    return stored if stored.strip(_TITLE_BLANK) else None


def from_prose(text: str) -> dict:
    """A document that states no structure: its one tab, `t.0`, holding `from_text`."""
    return {"tabs": [new_tab("t.0", "Tab 1", from_text(text), untitled=True)]}


def walk(tabs: list[dict], parent: dict | None = None, depth: int = 0):
    """Each tab, depth first as real lists them, with its parent and depth."""
    for tab in tabs:
        yield tab, parent, depth
        yield from walk(tab["childTabs"], tab, depth + 1)


def default_title(titles: Iterable[str], count: int) -> str:
    """The title real gives a tab that states none: ``Tab n`` for the ``count`` tabs the Doc then
    has, n climbing past each title already taken. Measured 2026-11-02: a Doc's eighth tab was
    `Tab 8`, and with `Tab 7` and `Tab 9` taken the next three were `Tab 8`, `Tab 10` and
    `Tab 11`; `TAB 7` took nothing."""
    taken = set(titles)
    while f"Tab {count}" in taken:
        count += 1
    return f"Tab {count}"


def from_record(file_id: str, rec: dict) -> dict:
    """A corpus record's `tabs`, or its `paragraphs`, `header` and `footer` as its one tab."""
    stated = rec.get("tabs") or [
        {k: rec[k] for k in ("paragraphs", "header", "footer") if rec.get(k) is not None}
    ]
    titles = [t["title"] for t in _stated_tabs(stated) if t.get("title")]
    built: list[str] = []

    def build(tab: dict, n: int) -> dict:
        seed = "" if n == 0 else f"t{n}."
        tid = "t.0" if n == 0 else tab_id(file_id, str(n))
        # as `addDocumentTab` takes a title, one taken once rewritten getting the default
        title = tab_title(tab.get("title") or "")
        untitled = n == 0 and not tab.get("title") and len(list(_stated_tabs(stated))) == 1
        if title is None or title in built:
            title = default_title(titles, n + 1)
        titles.append(title)
        built.append(title)
        notes: dict = {}
        lists: dict = {}
        body = from_paragraphs(file_id, tab["paragraphs"], seed, notes, lists)
        out = new_tab(tid, title, body, untitled=untitled)
        if tab.get("icon"):
            out["tabProperties"]["iconEmoji"] = tab["icon"]
        for kind in ("header", "footer"):
            if tab.get(kind) is not None:
                sid = segment_id(file_id, f"{seed}{kind}")
                out[f"{kind}s"][sid] = _stated(file_id, tab[kind], f"{seed}{kind}.", None, lists)
        out["footnotes"] = notes
        out["lists"] = lists
        return out

    ordinals = itertools.count()

    def tree(tabs: list[dict]) -> list[dict]:
        out = []
        for tab in tabs:
            built = build(tab, next(ordinals))
            built["childTabs"] = tree(tab.get("tabs") or [])
            out.append(built)
        return out

    tabs = tree(stated)
    return {"tabs": tabs, **({"tabbed": True} if len(list(walk(tabs))) > 1 else {})}


def _stated_tabs(tabs: list[dict]):
    for tab in tabs:
        yield tab
        yield from _stated_tabs(tab.get("tabs") or [])


def record_text(rec: dict) -> str:
    """A corpus record's text as Drive's search reads it (`document_text`)."""
    return document_text(from_record("", rec))


def document_text(doc: dict) -> str:
    """A stored document's text as Drive's search reads it: each tab's title, but the default of a
    lone tab in a Doc that never held more than one, then its body, headers, footers and footnotes,
    depth first, one line per paragraph, a segment holding no text giving none. Measured 2026-11-03:
    `fullText contains` found a word only in a first or second tab's header, footer or footnote or a
    child tab's header or footer, in an added or a renamed tab's title and not the old one, and in a
    lone tab's title once renamed, and `Tab` in a Doc of several tabs, one untitled, and in one
    whose tabs were deleted back to one, but not in a Doc that only ever had one untitled tab; and a
    footnote reference or a page break parted the words either side of it as a line break does
    (`routers.google._in_a_line`). Each paragraph of a table's cells is a line of its own:
    measured 2026-11-03, no phrase was found across a cell's, a row's or a table's edge."""
    tabs = [tab for tab, *_ in walk(doc["tabs"])]
    lines = []
    for tab in tabs:
        title = tab["tabProperties"]["title"]
        if doc.get("tabbed") or title != default_title((), 1):
            lines.append(title)
        for segment in (
            tab["body"],
            *tab["headers"].values(),
            *tab["footers"].values(),
            *tab["footnotes"].values(),
        ):
            text = _paired(
                "".join(
                    pe["textRun"]["content"] if "textRun" in pe else "\n"
                    for paragraph in paragraphs_of(segment)
                    for pe in paragraph["elements"]
                )[:-1]
            )
            if text.strip():
                lines.append(text)
    return "\n".join(lines)


def footnote_numbers(tab: dict) -> dict[str, str]:
    """Each footnote's `footnoteNumber`, by its reference's place in the tab's body: measured
    2026-11-02, a footnote made before another's reference became `1` and the other `2`, and a
    second tab's first footnote was `1`."""
    refs = [
        pe["footnoteReference"]["footnoteId"]
        for paragraph in paragraphs_of(tab["body"])
        for pe in paragraph["elements"]
        if "footnoteReference" in pe
    ]
    return {fid: str(n) for n, fid in enumerate(refs, 1)}


def indexed(
    content: list[dict], numbers: dict[str, str] | None = None, lone: bool = False
) -> list[dict]:
    """Stored content as real serves it, each structural element and paragraph element carrying
    its `startIndex` and `endIndex` in UTF-16 code units, those two first, and a footnote
    reference its `footnoteNumber`. Content opens at 0, a body with its section break and a header,
    footer or footnote with its first paragraph, and a zero `startIndex` is left out, as proto3
    leaves out every zero. A link to a heading is `_linked`'s. A table's indices are `TABLE`'s,
    and it serves its `rows` and `columns`."""
    return _indexed(content, 0, numbers, lone)[0]


def _indexed(
    content: list[dict], at: int, numbers: dict[str, str] | None, lone: bool
) -> tuple[list[dict], int]:
    out = []
    for el in content:
        if "sectionBreak" in el:
            out.append(_span(at, at + 1) | el)
            at += 1
            continue
        if "table" in el:
            table = el["table"]
            start, at = at, at + 1
            rows = []
            for row in table["tableRows"]:
                row_start, at = at, at + 1
                cells = []
                for cell in row["tableCells"]:
                    cell_start, at = at, at + 1
                    inner, at = _indexed(cell["content"], at, numbers, lone)
                    cells.append(
                        _span(cell_start, at)
                        | {"content": inner, "tableCellStyle": cell["tableCellStyle"]}
                    )
                rows.append(
                    _span(row_start, at)
                    | {"tableCells": cells, "tableRowStyle": row["tableRowStyle"]}
                )
            at += 1
            served = {
                "rows": len(rows),
                "columns": len(table["tableStyle"]["tableColumnProperties"]),
                "tableRows": rows,
                "tableStyle": table["tableStyle"],
            }
            out.append(_span(start, at) | {"table": served})
            continue
        start = at
        elements = []
        for pe in el["paragraph"]["elements"]:
            if "textRun" in pe:
                run = pe["textRun"]
                end = at + utf16_len(run["content"])
                pe = {"textRun": {"content": _served_text(run["content"])} | _run_style(run, lone)}
            elif "footnoteReference" in pe:
                end = at + 1
                ref = pe["footnoteReference"]
                pe = {
                    "footnoteReference": {
                        "footnoteId": ref["footnoteId"],
                        "footnoteNumber": (numbers or {}).get(ref["footnoteId"], ""),
                        "textStyle": _linked(shown(ref["textStyle"]), lone),
                    }
                }
            else:
                end = at + 1
                pe = {
                    "pageBreak": {"textStyle": _linked(shown(pe["pageBreak"]["textStyle"]), lone)}
                }
            elements.append(_span(at, end) | pe)
            at = end
        paragraph = {
            "elements": elements,
            **{k: v for k, v in el["paragraph"].items() if k != "elements"},
        }
        out.append(_span(start, at) | {"paragraph": paragraph})
    return out, at


def document_tab(tab: dict, lone: bool = False) -> dict:
    """A stored tab as real serves its `documentTab`, and as a Doc's flat members when it is the
    first tab, ``lone`` when it is the Doc's only one (`_linked`): the body, then the header,
    footer and footnotes it has, then its styles (measured 2026-11-02)."""
    numbers = footnote_numbers(tab)
    out: dict = {"body": {"content": indexed(tab["body"], numbers, lone)}}
    for kind, key in (
        ("headers", "headerId"),
        ("footers", "footerId"),
        ("footnotes", "footnoteId"),
    ):
        if tab[kind]:
            out[kind] = {
                sid: {key: sid, "content": indexed(c, None, lone)} for sid, c in tab[kind].items()
            }
    out["documentStyle"] = document_style(
        next(iter(tab["headers"]), None), next(iter(tab["footers"]), None), tab.get("documentStyle")
    )
    out["namedStyles"] = (
        copy.deepcopy(tab["namedStyles"]) if "namedStyles" in tab else named_styles()
    )
    if tab["lists"]:
        out["lists"] = {lid: tab["lists"][lid] for lid in sorted(tab["lists"])}
    if tab["namedRanges"]:
        out["namedRanges"] = named_ranges(tab["namedRanges"])
    return out


def named_ranges(made: list[dict]) -> dict:
    """A tab's named ranges as real serves them: one entry per name, holding the ranges of that
    name in the order a Java `HashMap` keyed by the ids of every range of the tab iterates them
    (measured 2026-11-05 on eight names of three ranges each, all eight in that order and five
    in the order of a map of the name's own ids), and the names in the order a Java `HashMap`
    filled in the order the ranges were made iterates them (measured 2026-11-02 and 2026-11-03;
    the reads that differed are counted in docs/write-overlay.md)."""
    by_id = {named["namedRangeId"]: named for named in made}
    by_name: dict[str, list[dict]] = {named["name"]: [] for named in made}
    for i in _java_hash_order(by_id):
        by_name[by_id[i]["name"]].append(by_id[i])
    return {
        name: {"name": name, "namedRanges": by_name[name]} for name in _java_hash_order(by_name)
    }


def _java_hash_order(keys: Iterable[str]) -> list[str]:
    """``keys``, put in this order into a `java.util.HashMap` of the default capacity, in the order
    it iterates them: by bucket, a bucket's keys in the order they came, the table doubling past
    three quarters full."""
    size, table = 16, [[] for _ in range(16)]
    for n, key in enumerate(keys, 1):
        table[_java_bucket(key, size)].append(key)
        if n > size * 3 // 4:
            size *= 2
            grown = [[] for _ in range(size)]
            for chain in table:
                for k in chain:
                    grown[_java_bucket(k, size)].append(k)
            table = grown
    return [k for chain in table for k in chain]


def _java_bucket(key: str, size: int) -> int:
    """The bucket of ``key`` among ``size``: `String.hashCode` over its UTF-16 code units, its high
    half folded into its low as `HashMap` folds it."""
    data = key.encode("utf-16-be", "surrogatepass")
    h = 0
    for i in range(0, len(data), 2):
        h = (31 * h + int.from_bytes(data[i : i + 2], "big")) & 0xFFFFFFFF
    return (h ^ (h >> 16)) & (size - 1)


def _span(start: int, end: int) -> dict:
    return ({"startIndex": start} if start else {}) | {"endIndex": end}


def _run_style(run: dict, lone: bool) -> dict:
    return {"textStyle": _linked(shown(run["textStyle"]), lone)} if "textStyle" in run else {}


def _linked(style: dict, lone: bool) -> dict:
    """A style whose link goes to a heading, as real serves it: measured 2026-11-03, `heading`
    with its `id` and `tabId` under `includeTabsContent` and on a Doc of several tabs, but by its
    `headingId` alone on the flat read of a Doc of one tab (``lone``)."""
    heading = style.get("link", {}).get("heading")
    if heading is None or not lone:
        return style
    return style | {"link": {"headingId": heading["id"]}}


# --- a body opened for a write --------------------------------------------------------------------
#
# Measured against the live Docs v1 API on 2026-10-29, as a Workspace member writing a Doc it owns,
# through `documents.batchUpdate`'s `insertText`, `deleteContentRange` and `replaceAllText`.

# An extended grapheme cluster of Unicode's text segmentation (UAX 29): measured, an insert is
# refused exactly where one has no boundary, on 33 sequences of combining and spacing marks, ZWJ
# and ZWNJ, skin tones, flags of regional indicators and of tag characters, Hangul jamo of every
# block, a Prepend and a variation selector, and taken after a ZWJ that follows a letter.
_CLUSTER = regex.compile(r"\X")

# What `replaceAllText` compares in place of each character it changes, matched case or not and
# in a regular expression alike: measured by replacing each ASCII letter and ten pairs (`ae`,
# `dz`, `ss`, ...) in a Doc of every letter in U+00C0-U+024F, U+0250-U+02AF and U+1E00-U+1EFF.
# A letter whose canonical decomposition starts with a base letter compares as that letter, and
# 104 others as the table says (`ø` as `o`, `æ` as `ae`, `ß` as `ss`, `×` as `x`); `ﬁ`, `ẞ`,
# fullwidth, Greek and Cyrillic letters, and every character outside the table, compare as
# themselves.
_FOLD: dict[str, str] = json.loads(
    (Path(__file__).parent / "data" / "gdocs_fold.json").read_text(encoding="utf-8")
)


def _fold(text: str) -> tuple[str, list[tuple[int, int]]]:
    """``text`` as `replaceAllText` compares it, with the ``[start, end)`` in ``text`` of each
    character of the result. A combining mark folds into the character before it, whatever that
    is: measured, `e` and U+0301 were replaced as one by a match of `e`, as were `ж`, `α`, `1` and
    `日` with it, and a search for U+0301 alone matched nothing. A mark that starts the text moves
    every character after it on by one: measured on three Docs, a match of `a` in U+0301 `ab`
    replaced the `b`."""
    out: list[str] = []
    spans: list[tuple[int, int]] = []
    shift = 0
    for pos, c in enumerate(text):
        if unicodedata.category(c) == "Mn":
            if not spans:
                shift += 1
                continue
            start = spans[-1][0]
            n = len(_FOLD.get(text[start], text[start]))
            spans[-n:] = [(start, pos + 1)] * n
            continue
        folded = _FOLD.get(c, c)
        out.append(folded)
        at = min(pos + shift, len(text) - 1)
        spans += [(at, at + 1)] * len(folded)
    return "".join(out), spans


def _unfold(spans: list[tuple[int, int]], start: int, end: int) -> tuple[int, int]:
    """The characters a match of ``[start, end)`` in a `_fold` result replaces. One that ends
    inside a character's fold stops before that character, unless it lies wholly within the fold
    from its first letter, when it takes the character and the one before it: measured on `æ` and
    `Ǆ` after `x`, `ß` after `x`, `x\\n` and a space, `xa` in `xæ` leaving `æ` and `a` in `xæ`
    replacing both."""
    begin, finish = spans[start][0], spans[end - 1][1]
    if end < len(spans) and spans[end] == spans[end - 1]:
        if spans[start] == spans[end - 1] and (start == 0 or spans[start - 1] != spans[start]):
            begin = max(begin - 1, 0)
        else:
            finish = max(spans[end - 1][0], begin)
    return begin, finish


def _caseless(c: str) -> str:
    """One character as a search without `matchCase` compares it, by its simple case mappings:
    measured, `s` matched `ſ`, `k` the Kelvin sign and `i` the `I` that `İ` folds to."""
    upper = c.upper() if len(c.upper()) == 1 else c
    lower = upper.lower()
    return lower if len(lower) == 1 else upper


# `searchByRegex` reads a pattern as `java.util.regex` does, with `MULTILINE` and `UNIX_LINES`,
# and `CASE_INSENSITIVE` and `UNICODE_CASE` without `matchCase`: measured on 200 patterns. These
# are the classes Java reads in ASCII unless a `(?U)` asks otherwise, and whatever the case flags
# say: measured, without `matchCase` `\w` and `\p{Alpha}` took neither `ſ` nor the Kelvin sign.
_JAVA_CLASSES = {
    "d": "0-9",
    "s": " \\t\\n\\x0b\\f\\r",
    "w": "a-zA-Z_0-9",
    "h": " \\t\\xa0\\u1680\\u180e\\u2000-\\u200a\\u202f\\u205f\\u3000",
    "v": "\\n\\x0b\\f\\r\\x85\\u2028\\u2029",
}
_JAVA_POSIX = {
    "Lower": "a-z",
    "Upper": "A-Z",
    "ASCII": "\\x00-\\x7f",
    "Alpha": "a-zA-Z",
    "Digit": "0-9",
    "Alnum": "a-zA-Z0-9",
    "Punct": "!-/:-@\\[-`{-~",
    "Graph": "!-~",
    "Print": " -~",
    "Blank": " \\t",
    "Cntrl": "\\x00-\\x1f\\x7f",
    "XDigit": "0-9a-fA-F",
    "Space": " \\t\\n\\x0b\\f\\r",
}
# Java's property names past a general category, each as the members of a class: an `Is` binary
# property (its name in any case, with or without `_`), a `java` method of `Character`, and `all`,
# `L1` and `LD`.
# Measured: `\p{IsLetter}`, `\p{IsWhiteSpace}`, `\p{javaLowerCase}` and `\p{javaWhitespace}`
# took Java's characters, and `\p{isletter}`, `\p{Latin}` and `\p{Lowercase}` matched nothing.
_JAVA_CATEGORIES = frozenset(
    "L Lu Ll Lt Lm Lo LC M Mn Mc Me N Nd Nl No P Pc Pd Ps Pe Pi Pf Po S Sm Sc Sk So Z Zs Zl Zp C "
    "Cc Cf Co Cs Cn".split()
)
_JAVA_BINARY = {
    "ALPHABETIC": "\\p{Alphabetic}",
    "IDEOGRAPHIC": "\\p{Ideographic}",
    "LETTER": "\\p{L}",
    "LOWERCASE": "\\p{Lowercase}",
    "UPPERCASE": "\\p{Uppercase}",
    "TITLECASE": "\\p{Lt}",
    "PUNCTUATION": "\\p{P}",
    "CONTROL": "\\p{Cc}",
    "WHITESPACE": "\\p{White_Space}",
    "DIGIT": "\\p{Nd}",
    "HEXDIGIT": "\\p{Hex_Digit}",
    "JOINCONTROL": "\\p{Join_Control}",
    "NONCHARACTERCODEPOINT": "\\p{Noncharacter_Code_Point}",
    "ASSIGNED": "\\p{Assigned}",
    "EMOJI": "\\p{Emoji}",
    "EMOJIPRESENTATION": "\\p{Emoji_Presentation}",
    "EMOJIMODIFIER": "\\p{Emoji_Modifier}",
    "EMOJIMODIFIERBASE": "\\p{Emoji_Modifier_Base}",
    "EMOJICOMPONENT": "\\p{Emoji_Component}",
    "EXTENDEDPICTOGRAPHIC": "\\p{Extended_Pictographic}",
}
_JAVA_METHODS = {
    "javaLowerCase": "\\p{Lowercase}",
    "javaUpperCase": "\\p{Uppercase}",
    "javaTitleCase": "\\p{Lt}",
    "javaDigit": "\\p{Nd}",
    "javaDefined": "\\p{Assigned}",
    "javaLetter": "\\p{L}",
    "javaLetterOrDigit": "\\p{L}\\p{Nd}",
    "javaAlphabetic": "\\p{Alphabetic}",
    "javaIdeographic": "\\p{Ideographic}",
    "javaSpaceChar": "\\p{Z}",
    "javaWhitespace": "[\\t\\n\\x0b\\f\\r\\x1c-\\x1f\\p{Z}]--[\\xa0\\u2007\\u202f]",
    "javaISOControl": "\\x00-\\x1f\\x7f-\\x9f",
    "javaMirrored": "\\p{Bidi_Mirrored}",
    "javaJavaIdentifierStart": "\\p{L}\\p{Nl}\\p{Sc}\\p{Pc}",
    "javaJavaIdentifierPart": (
        "\\p{L}\\p{Nl}\\p{Sc}\\p{Pc}\\p{Nd}\\p{Mn}\\p{Mc}\\x00-\\x08\\x0e-\\x1b\\x7f-\\x9f\\p{Cf}"
    ),
    "javaUnicodeIdentifierStart": "\\p{ID_Start}",
    "javaUnicodeIdentifierPart": "\\p{ID_Continue}\\x00-\\x08\\x0e-\\x1b\\x7f-\\x9f\\p{Cf}",
    "javaIdentifierIgnorable": "\\x00-\\x08\\x0e-\\x1b\\x7f-\\x9f\\p{Cf}",
    "all": "\\x00-\\U0010ffff",
    "L1": "\\x00-\\xff",
    "LD": "\\p{L}\\p{Nd}",
}
# `\p{Lower}` and `\p{Upper}` under a case-insensitive flag take both ASCII cases, and never `ſ`
# or the Kelvin sign: measured, without `matchCase` `\p{Upper}` took `a` and `B`, and
# `\p{Lower}` neither `ſ` nor the Kelvin sign.
_JAVA_CASED = {
    "Lower": "(?:(?-i:[a-z])|(?=(?-i:[A-Z]))[a-z])",
    "Upper": "(?:(?-i:[A-Z])|(?=(?-i:[a-z]))[A-Z])",
}
_JAVA_KEYS = {
    "script": "Script",
    "sc": "Script",
    "block": "Block",
    "blk": "Block",
    "general_category": "General_Category",
    "gc": "General_Category",
}
# The letters Java reads after a backslash; any other is a pattern it refuses (measured, `\m`).
_JAVA_ESCAPES = frozenset("tnrfaecxu0123456789dDsSwWhHvVRXbBAGZzQEpPkN")
_JAVA_WORD = "(?-i:[a-zA-Z_0-9])"
_JAVA_BOUNDARY = f"(?:(?<={_JAVA_WORD})(?!{_JAVA_WORD})|(?<!{_JAVA_WORD})(?={_JAVA_WORD}))"
_JAVA_INSIDE = f"(?:(?<={_JAVA_WORD})(?={_JAVA_WORD})|(?<!{_JAVA_WORD})(?!{_JAVA_WORD}))"
_JAVA_FLAGS = regex.compile(r"\(\?([idmsuxU]*)(?:-([idmsuxU]*))?([:)])")
_JAVA_NAMED = regex.compile(r"\(\?<([a-zA-Z][a-zA-Z0-9]*)>")
_JAVA_COUNT = regex.compile(r"\{\d+(?:,\d*)?\}")
_JAVA_OCTAL = regex.compile(r"[0-3][0-7]{2}|[0-7]{1,2}")
# Measured: `\x{}`, `\x{zz}`, `\x{+41}` and `\x{110000}` matched nothing, `\x{10FFFF}` and
# `\x{0041}` compiled, and `\uD83D\uDE00` matched an emoji that `\uD83D` alone missed.
_JAVA_HEX = {
    "x": regex.compile(r"[0-9a-fA-F]{2}"),
    "u": regex.compile(r"[0-9a-fA-F]{4}"),
    "{": regex.compile(r"\{([0-9a-fA-F]+)\}"),
}
_JAVA_LOW = regex.compile(r"\\u([dD][c-fC-F][0-9a-fA-F]{2})")


def _java_property(name: str, ascii_classes: bool) -> str | None:
    """The members of the class Java's ``\\p{name}`` names, or None for a name it refuses."""
    if ascii_classes and name in _JAVA_POSIX:
        return _JAVA_POSIX[name]
    if name in _JAVA_CATEGORIES or name in _JAVA_POSIX:
        return f"\\p{{{name}}}"
    if name in _JAVA_METHODS:
        return _JAVA_METHODS[name]
    key, _, value = name.partition("=")
    if value:
        return f"\\p{{{_JAVA_KEYS[key.lower()]}={value}}}" if key.lower() in _JAVA_KEYS else None
    if name.startswith("Is"):
        rest = name[2:]
        binary = _JAVA_BINARY.get(rest.upper().replace("_", "").replace(" ", ""))
        return binary or (f"\\p{{{rest}}}" if rest in _JAVA_CATEGORIES else f"\\p{{Script={rest}}}")
    if name.startswith("In"):
        return f"\\p{{Block={name[2:]}}}"
    return None


def _java_pattern(java: str, match_case: bool) -> str | None:
    """A `java.util.regex` pattern as the `regex` module reads it in its version-1 syntax, or None
    for one Java does not compile. With ``match_case``, a `(?i)` with no `u` or `U` flag beside it
    folds ASCII's case alone, so a non-ASCII letter outside a class keeps its case, written as
    itself or as an escape: measured, `(?i)ж`, `(?i)\\x{436}` and `(?i)\\Qж\\E` missed `Ж`,
    `(?iu)ж` matched it, and `(?i)\\p{Lu}` took `a` and `Б`. Measured too: `{,2}`, `(?#c)`, `(?R)`,
    `(?1)`, `(?&n)`, `(?P<n>`, `(?|`, `(?(1)`, `\\K`, `\\m` and a group name used twice matched
    nothing, `[[:alpha:]]` matched `:`, `\\0101` matched `A`, and under `(?x)` a class drops its
    spaces and `[#a]` is a comment left open."""
    named = [m[1] for m in _JAVA_FLAGS.finditer(java)]
    ascii_classes = not any("U" in n for n in named)
    ascii_case = (
        match_case and any("i" in n for n in named) and not any("u" in n or "U" in n for n in named)
    )
    groups = [m[1] for m in _JAVA_NAMED.finditer(java)]
    if len(groups) != len(set(groups)):
        return None
    out: list[str] = []
    depth = 0
    spaced = False

    def literal(ch: str) -> str:
        if ascii_case and not depth and not ch.isascii() and ch.lower() != ch.upper():
            return f"(?-i:{regex.escape(ch)})"
        return regex.escape(ch)

    i = 0
    while i < len(java):
        c = java[i]
        if c == "\\":
            if i + 1 >= len(java):
                return None
            e = java[i + 1]
            i += 2
            if e.isalpha() and e not in _JAVA_ESCAPES:
                return None
            if e == "Q":
                end = java.find("\\E", i)
                quoted = java[i:] if end < 0 else java[i:end]
                i = len(java) if end < 0 else end + 2
                out.append("".join(map(literal, quoted)))
            elif e in "hHvV" or (ascii_classes and e in "dDsSwW"):
                members = _JAVA_CLASSES[e.lower()]
                made = f"[{'^' if e.isupper() else ''}{members}]"
                out.append(made if depth else f"(?-i:{made})")
            elif e == "R" and not depth:
                out.append(f"(?:\\r\\n|[{_JAVA_CLASSES['v']}])")
            elif e in "bB" and ascii_classes and not depth:
                out.append(_JAVA_BOUNDARY if e == "b" else _JAVA_INSIDE)
            elif e == "z" and not depth:
                out.append("\\Z")
            elif e == "Z" and not depth:
                out.append("(?=\\n?\\Z)")
            elif e == "0":
                digits = _JAVA_OCTAL.match(java, i)
                if not digits:
                    return None
                out.append(literal(chr(int(digits[0], 8))))
                i = digits.end()
            elif e == "x" and java[i : i + 1] == "{":
                digits = _JAVA_HEX["{"].match(java, i)
                if not digits or int(digits[1], 16) > 0x10FFFF:
                    return None
                out.append(literal(chr(int(digits[1], 16))))
                i = digits.end()
            elif e in "xu":
                digits = _JAVA_HEX[e].match(java, i)
                if not digits:
                    return None
                code = int(digits[0], 16)
                i = digits.end()
                low = _JAVA_LOW.match(java, i) if 0xD800 <= code < 0xDC00 else None
                if low:
                    code = 0x10000 + (code - 0xD800) * 0x400 + int(low[1], 16) - 0xDC00
                    i = low.end()
                out.append(literal(chr(code)))
            elif e == "c" and i < len(java):
                out.append(literal(chr(ord(java[i]) ^ 64)))
                i += 1
            elif e == "e":
                out.append("\\x1b")
            elif e == "k" and java[i : i + 1] == "<":
                end = java.find(">", i)
                if end < 0:
                    return None
                out.append(f"(?P={java[i + 1 : end]})")
                i = end + 1
            elif e in "pPN" and java[i : i + 1] == "{":
                end = java.find("}", i)
                if end < 0:
                    return None
                name = java[i + 1 : end]
                i = end + 1
                if e == "N":
                    try:
                        out.append(literal(unicodedata.lookup(name)))
                    except KeyError:
                        return None
                    continue
                members = _java_property(name, ascii_classes)
                if members is None:
                    return None
                made = f"[{'^' if e == 'P' else ''}{members}]"
                if not depth and ascii_classes and name in _JAVA_CASED:
                    cased = _JAVA_CASED[name]
                    made = cased if e == "p" else f"(?:(?!{cased})[\\s\\S])"
                elif not depth and ascii_classes and name in _JAVA_POSIX:
                    made = f"(?-i:{made})"
                out.append(made)
            else:
                out.append("\\" + e)
            continue
        if depth:
            if spaced and c in " \t\n\x0b\f\r":
                i += 1
                continue
            if spaced and c == "#":
                end = java.find("\n", i)
                i = len(java) if end < 0 else end + 1
                continue
            if c == "[":
                depth += 1
                out.append("[\\:" if java[i + 1 : i + 2] == ":" else "[")
                i += 2 if java[i + 1 : i + 2] == ":" else 1
                continue
            if c == "]":
                depth -= 1
            elif c in "|~-" and java[i + 1 : i + 2] == c:
                out.append(c + "\\" + c)
                i += 2
                continue
            out.append(c)
            i += 1
            continue
        if c == "[":
            depth = 1
            out.append(c)
            if java[i + 1 : i + 2] == "^":
                out.append("^")
                i += 1
            if java[i + 1 : i + 2] == "]":
                out.append("\\]")
                i += 1
            i += 1
            continue
        if c == "(" and (flags := _JAVA_FLAGS.match(java, i)):
            spaced = ("x" in flags[1] or spaced) and "x" not in (flags[2] or "")
            on = flags[1].translate(str.maketrans("", "", "duU"))
            off = (flags[2] or "").translate(str.maketrans("", "", "duU"))
            group = on + (f"-{off}" if off else "")
            if group or flags[3] == ":":
                out.append(f"(?{group}{flags[3]}")
            i = flags.end()
            continue
        if c == "(" and java.startswith("(?", i):
            after = java[i + 2 : i + 4]
            if not (
                after[:1] in ("=", "!", ">") or after in ("<=", "<!") or _JAVA_NAMED.match(java, i)
            ):
                return None
        if c == "{" and not _JAVA_COUNT.match(java, i):
            return None
        out.append(f"(?-i:{c})" if ascii_case and not c.isascii() and c.lower() != c.upper() else c)
        i += 1
    return "".join(out)


def _unlinked(style: dict) -> dict:
    """A run's style with its link taken off, along with the underline and colour a link brings:
    what text written next to a link, and not inside it, is given."""
    return {
        k: v
        for k, v in style.items()
        if k not in ("link", "underline") and not (k == "foregroundColor" and v == _LINK_COLOR)
    }


def _left(style: dict, named: str) -> dict:
    """A `paragraphStyle` once its paragraph leaves ``named``: each member ``named`` gives the same
    value taken off, its direction kept. Measured 2026-11-03: a paragraph given a START alignment
    and a line spacing of 115 lost both made a HEADING_2, as normal text gives them, and a cell's
    paragraph kept its line spacing of 100 and its widow control off and lost the alignment,
    spacing, borders, indents and shading it stated."""
    given = {**_PARAGRAPH_STYLES["NORMAL_TEXT"], **_PARAGRAPH_STYLES.get(named, {})}
    return {k: v for k, v in style.items() if k == "direction" or given.get(k) != v}


def _resolved(named: str) -> dict:
    """The text style a paragraph of ``named`` style gives its runs: its own, over normal
    text's."""
    return {**_TEXT_STYLES["NORMAL_TEXT"], **_TEXT_STYLES.get(named, {})}


def _ordered(style: dict, cleared: set) -> dict:
    out = {k: style[k] for k in TEXT_STYLE_ORDER if k in style}
    return out | ({CLEARED: sorted(cleared)} if cleared else {})


def _restyled(style: dict, stated: dict, named: dict, newline: bool) -> dict:
    """One character's style once ``stated`` is set on it. Measured 2026-11-03:

    * a member set to its paragraph's named style's value is taken off, as is one stated None,
      and a member taken off is kept in `CLEARED` (`bold: false` set on normal text that was
      bold was served unstyled, and `italic: false` in a HEADING_6 was served), but for the
      underline and colour of linked text: `*` setting bold and a new link over a link and the
      text either side served one run, where text that had lost a font size stayed a run apart;
    * setting a link underlines the text and gives it `_LINK_COLOR`, but where the request
      states those members itself, and taking one off takes off the underline and the colour,
      whatever they were; neither reaches a newline;
    * bold and a weight together are `_weighed`'s."""
    out = dict(shown(style))
    cleared = set(style.get(CLEARED, ()))
    weighed = _weighed(style, stated)
    if weighed is not None:
        family, bold, _, mark = weighed
        stated = {k: v for k, v in stated.items() if k != "bold"} | {"weightedFontFamily": family}
        if bold:
            out["bold"] = True
            cleared.discard("bold")
        else:
            out.pop("bold", None)
            if mark:
                cleared.add("bold")
    linked = "link" in out

    def put(key: str, value) -> None:
        if value is None or value == named.get(key):
            if key in out:
                del out[key]
                if not (linked and key in ("underline", "foregroundColor")):
                    cleared.add(key)
        else:
            out[key] = value
            cleared.discard(key)

    for key, value in stated.items():
        if key != "link":
            put(key, value)
    if "link" in stated and not newline:
        link = stated["link"]
        put("link", link)
        if link is None:
            for key in ("underline", "foregroundColor"):
                if key not in stated:
                    put(key, None)
        else:
            if "underline" not in stated:
                put("underline", True)
            if "foregroundColor" not in stated:
                put("foregroundColor", copy.deepcopy(_LINK_COLOR))
    out = _ordered(out, cleared)
    if weighed is not None and weighed[2] is not None:
        out[STATED_WEIGHT] = weighed[2]
    elif weighed is None and STATED_WEIGHT in style and "weightedFontFamily" in out:
        out[STATED_WEIGHT] = style[STATED_WEIGHT]
    return out


def _weighed(style: dict, stated: dict) -> tuple[dict, bool, int | None, bool] | None:
    """A run's family, bold, the weight it holds unserved (`STATED_WEIGHT`) and whether the bold
    is marked taken off (`CLEARED`) once ``stated`` sets a weight or sets bold over one, or None
    where neither is so. Measured 2026-11-05 on Lato at each weight from 100 to 900, the weight
    set alone, with `bold: true` or `false` in one request or the next, and bold named with none
    after:

    * bold is served at 400 over a weight up to 700 and not at all over one past it, and a weight
      of 700 set alone is bold at 400; `bold: false` serves a weight of 700 or more as 400;
    * the weight stated is kept under both: `bold: false` after bold at 100 served 100, and bold
      after `bold: false` at 800 served 800; runs of one served style and two kept weights (100
      and 600 bold, 400 and 700 at `false`) stayed apart, and 700 alone and 400 bold were one run;
    * bold named with none serves the weight served, 400 over bold or `false` at 800;
    * a weight set alone takes the bold off; bold taken off so, by `false`, by bold named with none
      (over `false` at 800 too) or by bold over a weight past 700 on bold text stayed apart from
      the text either side, as any member taken off does, and bold over a weight past 700 on text
      that was not bold joined its neighbours of that weight."""
    if "weightedFontFamily" in stated:
        family = stated["weightedFontFamily"]
        if family is None:
            return None
        weight, bold, lowered = family["weight"], family["weight"] == 700, False
    else:
        family = shown(style).get("weightedFontFamily")
        if family is None or "bold" not in stated:
            return None
        bold = bool(style.get("bold"))
        weight = style.get(STATED_WEIGHT, family["weight"])
        lowered = STATED_WEIGHT in style and not bold
    was_bold, mark = bool(style.get("bold")), False
    if "bold" in stated:
        value = stated["bold"]
        if value is None:
            mark = was_bold or lowered
            weight = 400 if bold or lowered else weight
            bold = lowered = False
        elif value:
            bold, lowered = weight <= 700, False
        else:
            bold, lowered = False, weight >= 700
    mark = mark or was_bold and not bold
    if bold and weight == 700:
        weight = 400
    served = 400 if bold or lowered else weight
    return family | {"weight": served}, bold, None if served == weight else weight, mark


def _heading(style: dict) -> bool:
    return style.get("namedStyleType", "NORMAL_TEXT") != "NORMAL_TEXT"


def _join_runs(left: tuple[str, dict, int], chunks: Iterable[tuple[list, int]]) -> None:
    """The run that starts ``chunks`` (lists of characters in body order, each from an index)
    relabelled as the run of ``left``, the character before it, when the two are of one style: a
    delete that brings them together joins them. Only as far as the paragraph's newline, since a
    run is served per paragraph and a later delete of that newline joins what follows it anew. A
    footnote reference or page break is never one side of a join; once one is deleted, the runs
    either side join (measured 2026-11-02)."""
    if left[0] in _ELEMENTS or left[0] in _STRUCTURE:
        return
    right = None
    for chunk, begin in chunks:
        for i in range(begin, len(chunk)):
            c, style, run = chunk[i]
            if c in _ELEMENTS or c in _STRUCTURE:
                return
            if right is None:
                if style != left[1]:
                    return
                right = run
            if run != right:
                return
            chunk[i] = (c, style, left[2])
            if c == "\n":
                return


_REGEX = regex
# Version 1 reads Java's nested and intersected classes; simple case folding is Java's.
_REGEX_FLAGS = regex.V1 | regex.MULTILINE
_REGEX_CASELESS = regex.IGNORECASE


# a tab's last request in a batch that the next reads: its kind, the index
# `routers.google_docs._docs_write_index` gives for it, and the tab and segment it named
Previous = tuple[str | None, int | None, tuple[str, str] | None]


class Body:
    """A body, header, footer or footnote opened for a write: each character with the `TextStyle`
    of the run it sits in and that run, and each paragraph's `paragraphStyle`, every paragraph
    ending at a newline. A footnote reference is the character `FOOTNOTE` and a page break
    `PAGE_BREAK`, and :attr:`footnotes` holds the footnote of each reference in order. A write
    changes it in memory, and :meth:`content` is what is stored back.

    A run is kept apart from its neighbour of the same style until a delete brings the two
    together (`_run_at` says when an insert starts one): measured, deleting a bold run joined the
    unstyled runs either side of it.

    Positions here count characters; :meth:`position` turns a request's index, in UTF-16 code
    units, into one. A body opens with its section break, at index 0, and its first character
    is at 1; a header, footer or footnote has none, and its first character is at 0. The checks a
    request's refusal names are the router's (`routers.google_docs`), which asks :meth:`position`
    and :meth:`splits_cluster`."""

    def __init__(
        self,
        file_id: str,
        content: list[dict],
        revision: int,
        headings: Iterator[int] | None = None,
    ):
        self.file_id = file_id
        self.revision = revision
        self._section = content[0] if "sectionBreak" in content[0] else None
        self.base = 1 if self._section else 0
        self._runs = itertools.count()
        self.chars: list[tuple[str, dict, int]] = []
        self.paragraphs: list[dict] = []
        self.footnotes: list[str] = []
        self._flatten(content[self.base :])
        # the headings this write has made, counted across every segment a `Document` opens
        self._split = headings or itertools.count(1)
        self.ranges: list[dict] = []
        # the last request so far in this body's tab (`Document.note`), which `_reached` reads
        self.previous: Previous = (None, None, None)
        # the tab and segment this is, and the tab itself, set by `Document.open`
        self.key: tuple[str, str] | None = None
        self.tab: dict | None = None

    def _flatten(self, content: list[dict]) -> None:
        """Stored content as characters, a table as its `TABLE`, `ROW`, `CELL` and `TABLE_END`
        characters around its cells' content, each holding the style it is served with."""
        for el in content:
            if "sectionBreak" in el:
                self.chars.append((SECTION, el["sectionBreak"], next(self._runs)))
                continue
            if "table" in el:
                table = el["table"]
                self.chars.append((TABLE, {"tableStyle": table["tableStyle"]}, next(self._runs)))
                for row in table["tableRows"]:
                    style = {"tableRowStyle": row["tableRowStyle"]}
                    self.chars.append((ROW, style, next(self._runs)))
                    for cell in row["tableCells"]:
                        style = {"tableCellStyle": cell["tableCellStyle"]}
                        self.chars.append((CELL, style, next(self._runs)))
                        self._flatten(cell["content"])
                self.chars.append((TABLE_END, {}, next(self._runs)))
                continue
            for pe in el["paragraph"]["elements"]:
                n = next(self._runs)
                if "textRun" in pe:
                    run = pe["textRun"]
                    self.chars += [(c, run.get("textStyle", {}), n) for c in run["content"]]
                elif "footnoteReference" in pe:
                    self.chars.append((FOOTNOTE, pe["footnoteReference"]["textStyle"], n))
                    self.footnotes.append(pe["footnoteReference"]["footnoteId"])
                else:
                    self.chars.append((PAGE_BREAK, pe["pageBreak"]["textStyle"], n))
            self.paragraphs.append({k: v for k, v in el["paragraph"].items() if k != "elements"})

    @property
    def end(self) -> int:
        """The end index: one past the last newline."""
        return self.base + sum(utf16_len(c) for c, *_ in self.chars)

    def position(self, index: int) -> int | None:
        """The character an index falls before, or None when it falls between the two halves
        of a surrogate pair, a pair a style split (:meth:`cut`) among them. ``index`` is at least
        :attr:`base` and at most :attr:`end`."""
        at = self.base
        for pos, (c, *_) in enumerate(self.chars):
            if at == index:
                return None if pos and "\udc00" <= c <= "\udfff" else pos
            if at > index:
                return None
            at += utf16_len(c)
        return len(self.chars) if at == index else None

    def cut(self, index: int) -> int:
        """The character an index falls before, a character outside the BMP the index falls
        inside first split into its two halves, each a character of its own (`_served_text`)."""
        at = self.base
        for pos, (c, style, run) in enumerate(self.chars):
            if at == index:
                return pos
            if at < index < at + utf16_len(c):
                high, low = chr(0xD800 + ((ord(c) - 0x10000) >> 10)), chr(0xDC00 + (ord(c) & 0x3FF))
                self.chars[pos : pos + 1] = [(high, style, run), (low, style, run)]
                return pos + 1
            at += utf16_len(c)
        return len(self.chars)

    def splits_cluster(self, pos: int) -> bool:
        """Whether an insert before the character at ``pos`` would land inside a grapheme cluster
        (`_CLUSTER`). Inserting U+0301 after a letter composes a cluster and was taken, and a
        character a style split in two (`cut`) is still one: measured 2026-11-05, an insert inside
        a flag or a ZWJ sequence whose first character was made bold was refused."""
        if pos == 0 or pos >= len(self.chars):
            return False
        start = pos
        while start and self.chars[start - 1][0] not in _BOUNDARY:
            start -= 1
        end = pos
        while self.chars[end][0] != "\n":
            end += 1
        at = utf16_len("".join(c for c, *_ in self.chars[start:pos]))
        edge = 0
        text = _paired("".join(c for c, *_ in self.chars[start : end + 1]))
        for cluster in _CLUSTER.finditer(text):
            if edge >= at:
                break
            edge += utf16_len(cluster[0])
        return edge != at

    def in_paragraph(self, pos: int) -> bool:
        """Whether the character at ``pos`` is a paragraph's, and not a table's (`TABLE`)."""
        return pos < len(self.chars) and self.chars[pos][0] not in _STRUCTURE

    def in_table(self, pos: int) -> bool:
        """Whether ``pos`` is inside a table: after its start, up to and including its end."""
        depth = 0
        for c, *_ in self.chars[:pos]:
            depth += (c == TABLE) - (c == TABLE_END)
        return depth > 0

    def cuts_table(self, start: int, end: int) -> bool:
        """Whether deleting ``[start, end)`` would take part of a table and not the whole of it: a
        table's character, the newline that ends a cell or the newline before a table, with the
        table not inside the range. Measured 2026-11-03: a range of a whole table was taken, with
        or without text either side of it, and every range meeting part of one refused, a cell's
        last newline, the empty paragraph before a table and that paragraph's newline among
        them."""
        opened: list[int] = []  # where each table open at ``pos`` starts
        for pos, (c, *_) in enumerate(self.chars):
            if c == TABLE:
                opened.append(pos)
            mine = None
            if c in _TABLE:
                mine = opened[-1]
            elif c == "\n" and pos + 1 < len(self.chars):
                after = self.chars[pos + 1][0]
                if after == TABLE:
                    mine = pos + 1
                elif after in _TABLE:
                    mine = opened[-1]
            if c == TABLE_END:
                opened.pop()
            if (
                mine is not None
                and start <= pos < end
                and not (start <= mine and self._closes(mine) < end)
            ):
                return True
        return False

    def cuts_section(self, start: int, end: int) -> bool:
        """Whether deleting ``[start, end)`` would take a section break without the newline before
        it, or that newline without the break. Measured 2026-11-09: `a\n` and the break went,
        and so did the newline, the break and `b`, while the break and `b`, or the newline
        alone, were refused."""
        return any(
            (start <= pos - 1 < end) != (start <= pos < end)
            for pos, (c, *_) in enumerate(self.chars)
            if c == SECTION
        )

    def _closes(self, table: int) -> int:
        """The position of the `TABLE_END` of the table that starts at ``table``."""
        depth = 0
        for pos in range(table, len(self.chars)):
            c = self.chars[pos][0]
            depth += (c == TABLE) - (c == TABLE_END)
            if not depth:
                return pos
        raise ValueError(table)

    def _named(self, p: int) -> str:
        return self.paragraphs[p]["paragraphStyle"].get("namedStyleType", "NORMAL_TEXT")

    def _paragraph_of(self, pos: int) -> int:
        return sum(1 for c, *_ in self.chars[:pos] if c == "\n")

    def _starts_paragraph(self, pos: int) -> bool:
        return pos == 0 or self.chars[pos - 1][0] in _BOUNDARY

    def _style_at(self, pos: int, text: str) -> dict:
        """The style ``text`` inserted before ``pos`` takes: the character before it's, or at the
        start of a paragraph the first character's, the newline's in an empty one. A link is kept
        only between two characters of that link, and there only by text that does not start with
        a newline, which is unstyled; at a link's end the text takes the next character's style.
        Measured on inserts at both ends of and inside a bold run and a link, a bold link, a link
        inside bold text and an underlined paragraph, at the start of an italic paragraph after a
        struck-through newline, and into an empty paragraph."""
        if self._starts_paragraph(pos):
            style = self.chars[pos][1]
            return _unlinked(style) if "link" in style else style
        style, after = self.chars[pos - 1][1], self.chars[pos][1]
        if "link" not in style:
            return style
        if after.get("link") == style["link"]:
            return {} if text.startswith("\n") else style
        return _unlinked(after) if "link" in after else after

    def _run_at(self, pos: int, style: dict) -> int:
        """The run text in ``style`` inserted before ``pos`` joins. Text that lacks a member the
        character before it has (the newline before a paragraph's first character included) is a
        run of its own; otherwise it joins the run before it in the same paragraph when that is its
        style, else the run after it when that is. Measured: text at a link's end, italic text after
        a struck-through newline, and an unstyled character replaced after a bold one each stayed a
        run of their own, while text at the start of a heading, of an empty paragraph and of a bold
        paragraph after an unstyled newline, and a bold character replaced after an unstyled one,
        joined the run after it. A footnote reference or page break is no run to join: measured
        2026-11-02, text inserted right after a reference joined the run after it, and right
        before one the run before it."""
        return self._run_between(
            self._before(pos), self.chars[pos], style, self._starts_paragraph(pos)
        )

    def _first_style(self, pos: int) -> dict:
        """The style of the first character at or after ``pos`` that is not a table's: what text
        replacing a range from ``pos`` takes (measured 2026-11-03, a named range of a whole table
        replaced by `new` was one run with the paragraph after it)."""
        while self.chars[pos][0] in _STRUCTURE:
            pos += 1
        return self.chars[pos][1]

    def _before(self, pos: int) -> tuple[str, dict, int] | None:
        """The character before ``pos`` that a run may join, none at a segment's or a cell's
        start or after a table."""
        return self.chars[pos - 1] if pos and self.chars[pos - 1][0] not in _STRUCTURE else None

    def _run_between(
        self,
        before: tuple[str, dict, int] | None,
        after: tuple[str, dict, int],
        style: dict,
        at_start: bool,
    ) -> int:
        if before is not None and not before[1].keys() <= style.keys():
            return next(self._runs)
        if not at_start and before is not None and before[0] not in _ELEMENTS:
            if before[1] == style:
                return before[2]
        if after[0] not in _ELEMENTS and after[1] == style:
            return after[2]
        return next(self._runs)

    def _split_style(self, props: dict) -> dict:
        """The `paragraphStyle` and bullet of a paragraph an inserted newline makes: the ones it
        was cut from, a heading with a `headingId` of its own. Measured 2026-11-03, a newline
        inserted in a list paragraph made one more paragraph of that list at its level."""
        style = props["paragraphStyle"]
        out = {k: v for k, v in style.items() if k != "headingId"}
        if _heading(style):
            made = heading_id(self.file_id, f"r{self.revision}.{next(self._split)}")
            out = {"headingId": made} | out
        return props | {"paragraphStyle": out}

    def _units(self, pos: int) -> int:
        return self.base + sum(utf16_len(c) for c, *_ in self.chars[:pos])

    def _inserted(self, at: int, n: int) -> None:
        """Move :attr:`ranges` for ``n`` units inserted at index ``at``: measured 2026-11-02, text
        inserted strictly inside a named range grew it, and text at its start or end stayed out."""
        for r in self.ranges:
            if at <= r["startIndex"]:
                r["startIndex"] += n
                r["endIndex"] += n
            elif at < r["endIndex"]:
                r["endIndex"] += n

    def _deleted(self, start: int, end: int) -> None:
        """Move :attr:`ranges` for the units ``[start, end)`` deleted: measured 2026-11-03, a named
        range lost what of it was deleted, and one deleted whole was left empty, which
        `Document.settle` removes."""
        for r in self.ranges:
            self._deleted_one(r, start, end)

    @staticmethod
    def _deleted_one(r: dict, start: int, end: int) -> None:
        for key in ("startIndex", "endIndex"):
            x = r[key]
            r[key] = x if x <= start else start if x <= end else x - (end - start)

    def _replaced(self, start: int, end: int, n: int) -> None:
        """Move :attr:`ranges` for the units ``[start, end)`` replaced by ``n`` units: measured
        2026-11-03, a named range holding the replaced text, from its start or not, held the text
        that replaced it; one the replaced text held, or that was the replaced text exactly, was
        left empty; and one the replaced text overlapped lost what of it was replaced."""
        for r in self.ranges:
            s, e = r["startIndex"], r["endIndex"]
            if start <= s and e <= end:
                r["startIndex"] = r["endIndex"] = start
            elif s <= start and end <= e:
                r["endIndex"] = e + n - (end - start)
            else:
                self._deleted_one(r, start, end)
                if start <= r["startIndex"]:
                    r["startIndex"] += n
                    r["endIndex"] += n

    def insert(self, pos: int, text: str, style: dict | None = None) -> None:
        """``text`` before the character at ``pos``, every character of it in one style (`_style_at`
        unless given). Each newline in it ends a paragraph styled as the one it was inserted in;
        at a paragraph's start the new paragraphs come before the one they were cut from, which
        keeps its `headingId`, and anywhere else after it. Measured on newlines inserted at the
        start, middle and end of a heading."""
        at_start = self._starts_paragraph(pos)
        style = self._style_at(pos, text) if style is None else style
        run = self._run_at(pos, style)
        p = self._paragraph_of(pos)
        if self.ranges:
            self._inserted(self._units(pos), utf16_len(text))
        self.chars[pos:pos] = [(c, style, run) for c in text]
        own = self.paragraphs[p]
        made = [self._split_style(own) for _ in range(text.count("\n"))]
        if made:
            self.paragraphs[p : p + 1] = [*made, own] if at_start else [own, *made]

    def insert_footnote(self, pos: int, footnote_id: str) -> None:
        """A reference to ``footnote_id`` before the character at ``pos``, in the style text
        inserted there takes: measured 2026-11-02, a reference made inside a bold run, and right
        after one, was bold, and one after an unstyled space was not."""
        self.footnotes.insert(self._footnotes_before(pos), footnote_id)
        self.insert(pos, FOOTNOTE, self._style_at(pos, FOOTNOTE))

    def _footnotes_before(self, pos: int) -> int:
        return sum(1 for c, *_ in self.chars[:pos] if c == FOOTNOTE)

    def _drop_footnotes(self, spans: list[tuple[int, int]]) -> None:
        """Forget the footnote of each reference inside ``spans``, which a write is about to
        remove: measured 2026-11-02, a reference deleted or replaced took its footnote with it."""
        kept, k = [], 0
        for pos, (c, *_) in enumerate(self.chars):
            if c != FOOTNOTE:
                continue
            if not any(start <= pos < end for start, end in spans):
                kept.append(self.footnotes[k])
            k += 1
        self.footnotes = kept

    def delete(self, start: int, end: int) -> None:
        """The characters in ``[start, end)``. The paragraphs a deleted newline joins take the first
        one's style, or, when the range starts at that paragraph's start, the last one's. Measured
        on ranges from inside and from the start of a heading into the paragraph after it, and on
        whole paragraphs."""
        first = self._paragraph_of(start)
        joined = sum(1 for c, *_ in self.chars[start:end] if c == "\n")
        keep = first + joined if self._starts_paragraph(start) else first
        self._drop_footnotes([(start, end)])
        if self.ranges:
            self._deleted(self._units(start), self._units(end))
        del self.chars[start:end]
        if joined:
            self.paragraphs[first : first + joined + 1] = [self.paragraphs[keep]]
        if 0 < start < len(self.chars):
            _join_runs(self.chars[start - 1], [(self.chars, start)])

    def style(self, start: int, end: int, stated: dict) -> None:
        """``stated``'s `TextStyle` members set on the characters in ``[start, end)``, each one
        None taken off (`_restyled`). Measured 2026-11-03:

        * a range that stops at a paragraph's newline styles the newline too, but for a link;
        * a link set where another link already is relinks the whole of that one: text linked
          either side of the range took the new URL;
        * a paragraph of a list the range holds whole has its bullet styled too, with no member
          its named style already gives it (an italic list paragraph's bullet became `italic`
          alone, losing the `underline: false` it was made with).

        The runs the change leaves are `_settle`'s, once text whose link it takes off takes the
        style of the text after it where `_join_unlinked` says."""
        if end < len(self.chars) and self.chars[end][0] == "\n":
            end += 1
        link = stated.get("link")
        first, last = start, end
        if link is not None:
            had = [s.get("link") for _, s, _ in self.chars]
            while first and had[first - 1] is not None and had[first - 1] == had[first]:
                first -= 1
            while last < len(self.chars) and had[last] is not None and had[last] == had[last - 1]:
                last += 1
        p = self._paragraph_of(first)
        changed = [False] * len(self.chars)
        lost = []
        for pos in range(first, last):
            c, style, run = self.chars[pos]
            if c in _STRUCTURE:
                continue
            if start <= pos < end:
                if c == "\n" and self._starts_paragraph_at(pos, start):
                    self._style_bullet(p, stated)
                new = _restyled(style, stated, self._given(self._named(p)), c == "\n")
            else:
                new = style | {"link": link}
            changed[pos] = new != style
            if "link" in style and "link" not in new:
                lost.append(pos)
            self.chars[pos] = (c, new, run)
            p += c == "\n"
        self._join_unlinked(lost)
        self._settle(first, last, changed)

    def _join_unlinked(self, lost: list[int]) -> None:
        """Each stretch of one style among ``lost``, the characters whose link the change takes off,
        given the style of the character after it where that one has it but for `link` in its
        `CLEARED`, when the stretch opens the body or follows linked text. Measured 2026-11-04 on
        links in `Hello world`, real joined the text to the text after it when its link was taken
        off from a point inside it, after another link or at the body's start, and kept it a run
        apart from both sides when the link was taken off after unlinked text or a paragraph's
        newline, whether the range ended with the link or went past it."""
        a = 0
        while a < len(lost):
            style = self.chars[lost[a]][1]
            z = a + 1
            while z < len(lost) and lost[z] == lost[z - 1] + 1 and self.chars[lost[z]][1] == style:
                z += 1
            lo, hi = lost[a], lost[z - 1] + 1
            plain = _ordered(shown(style), set(style.get(CLEARED, ())) - {"link"})
            opens = not lo or "link" in self.chars[lo - 1][1] or a > 0 and lost[a - 1] == lo - 1
            if opens and hi < len(self.chars) and self.chars[hi][1] == plain:
                for i in range(lo, hi):
                    self.chars[i] = (self.chars[i][0], plain, self.chars[i][2])
            a = z

    def _given(self, named: str) -> dict:
        """The text style a paragraph of ``named`` style gives its runs, as its tab's named styles
        are now: measured 2026-11-09, `bold: false` on a letter of a paragraph whose tab's normal
        text a write made bold was kept, and 14 PT where it was made 14 PT was not."""
        styles = (self.tab or {}).get("namedStyles")
        if not styles:
            return _resolved(named)
        own = {s["namedStyleType"]: s.get("textStyle", {}) for s in styles["styles"]}
        return {**own.get("NORMAL_TEXT", {}), **own.get(named, {})}

    def _starts_paragraph_at(self, newline: int, start: int) -> bool:
        """Whether the paragraph that ``newline`` ends starts at or after ``start``."""
        pos = newline
        while pos and self.chars[pos - 1][0] not in _BOUNDARY:
            pos -= 1
        return pos >= start

    def _style_bullet(self, p: int, stated: dict) -> None:
        props = self.paragraphs[p]
        if "bullet" not in props:
            return
        named = self._given(self._named(p))
        restyled = shown(_restyled(props["bullet"]["textStyle"], stated, named, True))
        kept = {k: v for k, v in restyled.items() if v != named.get(k)}
        self.paragraphs[p] = props | {"bullet": props["bullet"] | {"textStyle": kept}}

    def _settle(self, first: int, last: int, changed: list[bool]) -> None:
        """The runs a style change leaves in ``[first, last)``. Measured 2026-11-03: a run the
        change splits stays apart from the text either side once the change is undone (`CLEARED`),
        while text the change gave a member joins a neighbour of its new style, and the pieces of
        one run the change left alike join again. So the characters that changed take a run of their
        own, one per run they came from and style they took, and each meets a neighbour of the same
        style (`CLEARED` included) as one run."""
        made: dict[tuple[int, str], int] = {}
        for pos in range(first, last):
            if not changed[pos]:
                made.clear()
                continue
            c, style, run = self.chars[pos]
            key = (run, json.dumps(style, sort_keys=True))
            if key not in made:
                made[key] = next(self._runs)
            self.chars[pos] = (c, style, made[key])
        for b in range(max(first, 1), min(last + 1, len(self.chars))):
            (lc, ls, lr), (rc, rs, rr) = self.chars[b - 1], self.chars[b]
            if lc == "\n" or not (changed[b - 1] or changed[b]) or ls != rs or lr == rr:
                continue
            if lc in _ELEMENTS or rc in _ELEMENTS or lc in _STRUCTURE or rc in _STRUCTURE:
                continue
            i = b
            while i < len(self.chars) and self.chars[i][2] == rr:
                self.chars[i] = (*self.chars[i][:2], lr)
                i += 1

    def floor(self, index: int) -> int:
        """The character an index falls before or inside."""
        at = self.base
        for pos, (c, *_) in enumerate(self.chars):
            at += utf16_len(c)
            if at > index:
                return pos
        return len(self.chars) - 1

    def paragraphs_in(self, start: int, end: int) -> range:
        """The paragraphs a range of indices overlaps, or for an empty one the paragraph it falls
        in: measured 2026-11-03, a range ending at a paragraph's first index left that paragraph
        out, and one of a newline alone held its paragraph alone. A table's character counts as the
        paragraph after it, the cell's first for a cell's, but a table's start or a row counts the
        paragraph of the newline it reaches (`_reached`)."""
        first, last = self.floor(start), self.floor(max(end - 1, start))
        found = range(self._paragraph_of(first), self._paragraph_of(last) + 1)
        tables = [p for p in range(first, last + 1) if self.chars[p][0] in (TABLE, ROW)]
        if end <= start or not tables:
            return found
        reached = self._reached(tables[0], start)
        if len(tables) == last + 1 - first:
            p = self._paragraph_of(self._newline_before(first) if reached else len(self.chars) - 1)
            return range(p, p + 1)
        if not reached:
            return found
        held = {self._paragraph_of(self._newline_before(p)) for p in tables}
        held |= {self._paragraph_of(p) for p in range(first, last + 1) if self.in_paragraph(p)}
        if self.chars[last][0] not in (TABLE, ROW):
            held |= set(found)
        return range(min(held), max(held) + 1)

    def reach(self, first: int, last: int) -> tuple[int, int] | None:
        """The characters `updateTextStyle` styles for ``[first, last)``: those, and when the last
        is a table's, the next character that is not (`paragraphs_in`); a table's end alone styles
        nothing, and a table's start or a row styles the newline it reaches instead (`_reached`).
        Measured 2026-11-03: as a batch's only request, bold over a table's empty paragraph and its
        start reached the first cell's first letter."""
        if last - first == 1 and self.chars[first][0] == TABLE_END:
            return None
        tables = [p for p in range(first, last) if self.chars[p][0] in (TABLE, ROW)]
        reached = bool(tables) and self._reached(tables[0], self._units(first))
        if tables and len(tables) == last - first:
            newline = self._newline_before(first) if reached else len(self.chars) - 1
            return newline, newline + 1
        if reached:
            first = min([first, *(self._newline_before(p) for p in tables)])
            if self.chars[last - 1][0] in (TABLE, ROW):
                return first, last
        if self.chars[last - 1][0] in _STRUCTURE:
            while self.chars[last][0] in _STRUCTURE:
                last += 1
            last += 1
        return first, last

    def _reached(self, pos: int, start: int) -> bool:
        """Whether a style or list request from index ``start`` over the table's start or row at
        ``pos`` reaches the newline before that character (`_newline_before`), or else the segment's
        last newline; a range of that character alone reaches nothing else. The request before it
        in the batch and in this tab decides (`previous`): it does after one in another segment, a
        `createHeader`, `createFooter` or `createFootnote`, one at the segment's end, the
        `insertTable` that made the table, or one whose location, range or cell's table starts at or
        past ``start``, and not after one before ``start`` or with none. A wider range that reaches
        the newline before the character reaches it with its text and, ending at a start or a row,
        nothing after that; one that does not reaches its text and, at a start or a row, the
        paragraph after it. Measured 2026-11-05 on 201 batches over tables of one to three rows and
        one inside a cell, and 2026-11-06 after each kind of request a batch takes, with writes in a
        header, a footnote and another tab."""
        kind, index, key = self.previous
        if kind is None:
            return False
        if kind == "create_footnote" or key != self.key or index is None:
            return True
        made = kind == "insert_table" and self._units(self._opening(pos)) == index + 1
        return index >= start or made

    def _newline_before(self, pos: int) -> int:
        """The nearest newline before ``pos``: for a table's start or its first row, the one before
        the table; for a later row, the last of the cell before it."""
        while self.chars[pos][0] != "\n":
            pos -= 1
        return pos

    def _opening(self, pos: int) -> int:
        """The position of the `TABLE` of the table whose start, row, cell or end ``pos`` is."""
        if self.chars[pos][0] == TABLE:
            return pos
        depth = 0
        for at in range(pos - 1, -1, -1):
            c = self.chars[at][0]
            if c == TABLE_END:
                depth += 1
            elif c == TABLE:
                if not depth:
                    return at
                depth -= 1
        raise ValueError(pos)

    def style_paragraph(self, p: int, stated: dict) -> None:
        """``stated``'s `ParagraphStyle` members set on paragraph ``p``, each one None taken off,
        its named style first. Measured 2026-11-03:

        * a heading keeps its `headingId` as another heading, loses it as normal text, and a
          paragraph made a heading takes a new one;
        * leaving a named style takes off each text style member of its runs, newline and bullet
          that the style gave them, with nothing kept of it in `CLEARED`, and the runs it leaves
          alike join: italic text made a HEADING_6 kept its italic, and lost it made normal text
          again, as one run with the rest of the paragraph; text 20 PT made a HEADING_1 kept it;
          and each paragraph member the style gives the same value (`_left`);
        * a named style set, its own included, takes off what `_unformat` takes off;
        * a paragraph member stated is kept though its named style gives the same value, a
          direction taken off is `LEFT_TO_RIGHT` again, and nothing else is checked or bounded."""
        props = self.paragraphs[p]
        style = dict(props["paragraphStyle"])
        old = style.get("namedStyleType", "NORMAL_TEXT")
        new = stated.get("namedStyleType", old)
        if new != old:
            self._leave_named(p, old)
            props = self.paragraphs[p]
            style = _left(style, old)
        if "namedStyleType" in stated:
            self._unformat(p)
            props = self.paragraphs[p]
        if new == "NORMAL_TEXT":
            style.pop("headingId", None)
        elif old == "NORMAL_TEXT":
            style["headingId"] = heading_id(self.file_id, f"r{self.revision}.{next(self._split)}")
        for key, value in stated.items():
            if value is None:
                style.pop(key, None)
            else:
                style[key] = value
        style.setdefault("direction", "LEFT_TO_RIGHT")
        ordered = {k: style[k] for k in PARAGRAPH_STYLE_ORDER if k in style}
        self.paragraphs[p] = props | {"paragraphStyle": ordered}

    def _paragraph_span(self, p: int) -> range:
        """Paragraph ``p``'s characters, its newline the last, a table's characters before it
        left out."""
        start, n = 0, 0
        for i, (c, *_) in enumerate(self.chars):
            if c in _STRUCTURE:
                start = i + 1
            elif c == "\n":
                if n == p:
                    return range(start, i + 1)
                start, n = i + 1, n + 1
        raise IndexError(p)

    def _unformat(self, p: int) -> None:
        """Take off each text style member but the link that every character before paragraph
        ``p``'s newline holds alike, a member a character lacks holding its named style's value,
        from them, their `CLEARED` and the newline; give linked text back the underline and colour
        of its link; take off each member of the newline that the character before it does not
        hold alike; and give a bullet the newline's style. Measured 2026-11-03, a named style set,
        the paragraph's own included: bold, 14 PT or red over the whole paragraph was taken off,
        and over three of its letters kept; bold over the whole paragraph and italic over three
        letters left the italic alone, and an italic set and taken off again left one run; a link
        over the whole paragraph or part of it was kept, its own colour back over red set on all
        the paragraph and its underline back where it had been taken off; bold, italic or
        underline on the newline alone was taken off, while 14 PT over the paragraph and 18 PT
        over its first three letters, or bold over it and taken off its first three, were kept
        everywhere; and a bullet, bold or 14 PT, was served as its newline was left."""
        span = self._paragraph_span(p)
        text = range(span.start, span.stop - 1)
        given = _resolved(self._named(p))
        styles = [shown(self.chars[pos][1]) for pos in text]
        keys = {k for pos in text for k in shown(self.chars[pos][1])}
        keys |= {k for pos in text for k in self.chars[pos][1].get(CLEARED, ())}
        alike = {
            k
            for k in keys - {"link"}
            if all(s.get(k, given.get(k)) == styles[0].get(k, given.get(k)) for s in styles)
        }
        changed = [False] * len(self.chars)
        for pos in span:
            c, style, run = self.chars[pos]
            new = {k: v for k, v in shown(style).items() if k not in alike}
            if "link" in new:
                new.setdefault("underline", True)
                new.setdefault("foregroundColor", copy.deepcopy(_LINK_COLOR))
            if pos == span.stop - 1:
                last = shown(self.chars[pos - 1][1]) if styles else {}
                new = {k: v for k, v in new.items() if last.get(k) == v}
            new = _ordered(new, set(style.get(CLEARED, ())) - alike)
            changed[pos] = new != style
            self.chars[pos] = (c, new, run)
        self._settle(span.start, span.stop, changed)
        props = self.paragraphs[p]
        if "bullet" in props:
            newline = shown(self.chars[span.stop - 1][1])
            self.paragraphs[p] = props | {"bullet": props["bullet"] | {"textStyle": newline}}

    def _leave_named(self, p: int, named: str) -> None:
        given = _resolved(named)
        span = self._paragraph_span(p)
        changed = [False] * len(self.chars)
        for pos in span:
            c, style, run = self.chars[pos]
            new = {k: v for k, v in style.items() if k == CLEARED or given.get(k) != v}
            changed[pos] = new != style
            self.chars[pos] = (c, new, run)
        self._settle(span.start, span.stop, changed)
        props = self.paragraphs[p]
        if "bullet" in props:
            kept = {k: v for k, v in props["bullet"]["textStyle"].items() if given.get(k) != v}
            self.paragraphs[p] = props | {"bullet": props["bullet"] | {"textStyle": kept}}

    def follows_paragraph(self, p: int) -> bool:
        """Whether paragraph ``p`` comes right after another, and not first or after a table's
        start, row, cell or end."""
        start = self._paragraph_span(p).start
        return start > 0 and self.chars[start - 1][0] == "\n"

    def leading_tabs(self, p: int) -> int:
        """Delete the tabs paragraph ``p`` opens with, and how many there were."""
        span = self._paragraph_span(p)
        n = 0
        while self.chars[span.start + n][0] == "\t":
            n += 1
        if n:
            self.delete(span.start, span.start + n)
        return n

    def set_bullet(self, p: int, list_id: str, level: int, indents: tuple[dict, dict]) -> None:
        """Make paragraph ``p`` an item of ``list_id`` at ``level``, its first line and start
        indented by ``indents``. Measured 2026-11-03, a bullet's text style is the paragraph's
        newline's with `underline: false`: a bold 14 PT paragraph's was bold, not underlined and
        14 PT, and one in a footnote 10 PT; and a cell's paragraph lost its `spacingMode`, which
        a paragraph outside a table holds only once a write sets it, and which is taken off there
        too, unmeasured."""
        newline = shown(self.chars[self._paragraph_span(p).stop - 1][1])
        text_style = _ordered(newline | {"underline": False}, set())
        bullet = {"listId": list_id} | ({"nestingLevel": level} if level else {})
        props = self.paragraphs[p]
        first, start = copy.deepcopy(indents)
        style = props["paragraphStyle"] | {"indentFirstLine": first, "indentStart": start}
        style.pop("spacingMode", None)
        self.paragraphs[p] = props | {
            "paragraphStyle": {k: style[k] for k in PARAGRAPH_STYLE_ORDER if k in style},
            "bullet": bullet | {"textStyle": text_style},
        }

    def drop_bullet(self, p: int) -> None:
        """Take paragraph ``p`` out of its list, indented as far as its level was: measured
        2026-11-03, an item at level 2 was left indented 72 PT, first line and start alike, and one
        at level 0 not at all, an indent it had been given before dropped either way, as was that
        of a paragraph in no list."""
        props = self.paragraphs[p]
        level = props.get("bullet", {}).get("nestingLevel", 0)
        style = {
            k: v
            for k, v in props["paragraphStyle"].items()
            if k not in ("indentFirstLine", "indentStart")
        }
        if level:
            indent = {"magnitude": 36 * level, "unit": "PT"}
            style |= {"indentFirstLine": indent, "indentStart": dict(indent)}
        ordered = {k: style[k] for k in PARAGRAPH_STYLE_ORDER if k in style}
        self.paragraphs[p] = {"paragraphStyle": ordered}

    def insert_table(self, pos: int, rows: int, columns: int) -> None:
        """A table of ``rows`` by ``columns`` empty cells before the character at ``pos``, after a
        newline that ends the paragraph there (`insert`). Measured 2026-11-03: inserted inside a
        paragraph, the table split it, the text before it keeping the paragraph's style; at a
        paragraph's start it followed an empty paragraph; and each cell's newline was in the style
        text inserted there takes, bold where it went between two bold characters. Measured
        2026-11-05: at the first index of a heading, a title or a subtitle, each cell's newline
        took what that named style gives text beyond normal text (`_TEXT_STYLES`) under the style
        the text there has, a font size of 20 PT at a HEADING_1 and of 14 PT where the heading's
        text was 14 PT; inside such a paragraph, nothing of it."""
        style = self._style_at(pos, "\n")
        if self._starts_paragraph(pos):
            named = _TEXT_STYLES.get(self._named(self._paragraph_of(pos)), {})
            normal = _TEXT_STYLES["NORMAL_TEXT"]
            style = {k: v for k, v in named.items() if normal.get(k) != v} | style
        self.insert(pos, "\n")
        made = new_table(rows, columns)["table"]
        chars: list[tuple[str, dict, int]] = [
            (TABLE, {"tableStyle": made["tableStyle"]}, next(self._runs))
        ]
        paragraphs = []
        for row in made["tableRows"]:
            chars.append((ROW, {"tableRowStyle": row["tableRowStyle"]}, next(self._runs)))
            for cell in row["tableCells"]:
                chars.append((CELL, {"tableCellStyle": cell["tableCellStyle"]}, next(self._runs)))
                chars.append(("\n", style, next(self._runs)))
                paragraphs.append(
                    {"paragraphStyle": cell["content"][0]["paragraph"]["paragraphStyle"]}
                )
        chars.append((TABLE_END, {}, next(self._runs)))
        self._put(pos + 1, chars, paragraphs)

    def _put(self, pos: int, chars: list[tuple[str, dict, int]], paragraphs: list[dict]) -> None:
        """``chars`` before the character at ``pos``, whole paragraphs and table characters only,
        and ``paragraphs`` their paragraphs' properties."""
        if self.ranges:
            self._inserted(self._units(pos), sum(utf16_len(c) for c, *_ in chars))
        p = self._paragraph_of(pos)
        self.chars[pos:pos] = chars
        self.paragraphs[p:p] = paragraphs

    def table_at(self, pos: int) -> bool:
        return pos < len(self.chars) and self.chars[pos][0] == TABLE

    def _coverings(self) -> list[tuple[range, range]]:
        """Each cell a merged cell covers, as the positions of its content, with the positions of
        the merged cell's content."""
        out = []
        for table, (c, *_) in enumerate(self.chars):
            if c != TABLE:
                continue
            grid = self.grid(table)
            for (r, col), (head_r, head_c) in self.merged(table).items():
                cell, head = grid[r][1 + col], grid[head_r][1 + head_c]
                out.append(
                    (range(cell + 1, self._cell_end(cell)), range(head + 1, self._cell_end(head)))
                )
        return out

    def uncovered(self, pos: int) -> int:
        """Where text or a table inserted before ``pos`` goes: there, or for a position in a cell
        a merged cell covers, before the merged cell's last newline. Measured 2026-11-09: `x` at a
        cell a merge of one row and two columns covered, and at each cell a merge of two by two
        covered, ended the merged cell's last paragraph, `p\nq` there made its last paragraph and
        one more, and a table there followed its last paragraph."""
        for cell, head in self._coverings():
            if pos in cell:
                return head.stop - 1
        return pos

    def covers(self, first: int, last: int) -> bool:
        """Whether ``[first, last)`` lies in one cell a merged cell covers."""
        return any(first in cell and last - 1 in cell for cell, _ in self._coverings())

    def uncovered_spans(self, first: int, last: int) -> list[tuple[int, int]]:
        """The characters a style over ``[first, last)`` reaches, as runs of positions: those, but
        for each cell a merged cell covers, the merged cell's content in place of the cell's.
        Measured 2026-11-09: bold over the newline of a covered cell, or from it into the next
        row, bolded the merged cell and not the covered one, and bold from the merged cell's start
        to the covered cell's end the merged cell alone."""
        coverings = self._coverings()
        touched = [head for cell, head in coverings if cell.start < last and first < cell.stop]
        if not touched:
            return [(first, last)]
        # a covered cell's own character too, so that a run stopping before it does not reach its
        # newline (`style`)
        hidden = {pos for cell, _ in coverings for pos in range(cell.start - 1, cell.stop)}
        reached = sorted(
            {pos for pos in range(first, last) if pos not in hidden}
            | {pos for head in touched for pos in head}
        )
        spans: list[tuple[int, int]] = []
        for pos in reached:
            if spans and spans[-1][1] == pos:
                spans[-1] = (spans[-1][0], pos + 1)
            else:
                spans.append((pos, pos + 1))
        return spans

    def uncovered_paragraphs(self, paragraphs: range) -> list[int]:
        """``paragraphs``, but for each cell a merged cell covers, the merged cell's paragraphs in
        place of the cell's (`uncovered_spans`): measured 2026-11-09, a paragraph style or bullets
        over a covered cell's newline reached every paragraph of the merged cell."""
        out = set(paragraphs)
        for cell, head in self._coverings():
            own = set(range(self._paragraph_of(cell.start), self._paragraph_of(cell.stop - 1) + 1))
            if own & out:
                out -= own
                out |= set(
                    range(self._paragraph_of(head.start), self._paragraph_of(head.stop - 1) + 1)
                )
        return sorted(out)

    def grid(self, table: int) -> list[list[int]]:
        """The table that starts at ``table``, as each row's cells' positions, each row's own
        position first."""
        rows: list[list[int]] = []
        depth = 0
        for pos in range(table + 1, len(self.chars)):
            c = self.chars[pos][0]
            if depth:
                depth += (c == TABLE) - (c == TABLE_END)
            elif c == TABLE:
                depth = 1
            elif c == ROW:
                rows.append([pos])
            elif c == CELL:
                rows[-1].append(pos)
            elif c == TABLE_END:
                return rows
        raise ValueError(table)

    def _cell_end(self, cell: int) -> int:
        """Where the cell at ``cell`` ends: the position of the next cell, row or table end of its
        table."""
        depth = 0
        for pos in range(cell + 1, len(self.chars)):
            c = self.chars[pos][0]
            if depth:
                depth += (c == TABLE) - (c == TABLE_END)
            elif c == TABLE:
                depth = 1
            elif c in _TABLE:
                return pos
        raise ValueError(cell)

    def _blank_cell(self, cell: int) -> tuple[list[tuple[str, dict, int]], list[dict]]:
        """A cell as a row or column made from the cell at ``cell`` holds it: its style, and one
        empty paragraph of its first paragraph's style without a bullet, its newline in the style
        of that paragraph's first character. Measured 2026-11-03: a row inserted under a HEADING_2
        cell had a HEADING_2 cell, under its `headingId`, where the cell beside it was normal
        text; one under a list item's cell was indented as the item and in no list; and one under
        a cell of 14 PT text ending in a bold, italic newline had a newline of 14 PT."""
        p = self._paragraph_of(cell + 1)
        first = self.chars[self._paragraph_span(p).start][1]
        chars = [
            (CELL, copy.deepcopy(self.chars[cell][1]), next(self._runs)),
            ("\n", first, next(self._runs)),
        ]
        props = copy.deepcopy(self.paragraphs[p])
        props.pop("bullet", None)
        return chars, [props]

    def span(self, table: int, row: int, column: int) -> tuple[int, int, int, int]:
        """The merged cell the cell at ``row`` and ``column`` belongs to, as its row, column, row
        span and column span: a cell no merge covers is its own, of one row and one column."""
        head = self.merged(table).get((row, column), (row, column))
        style = self._cell_style(table, *head)
        return (*head, style.get("rowSpan", 1), style.get("columnSpan", 1))

    def merged(self, table: int) -> dict[tuple[int, int], tuple[int, int]]:
        """Each cell of the table at ``table`` that a merged cell covers, by its row and column,
        and the row and column of the cell covering it."""
        out = {}
        for r, own in enumerate(self.grid(table)):
            for c, cell in enumerate(own[1:]):
                style = self.chars[cell][1]["tableCellStyle"]
                for dr in range(style.get("rowSpan", 1)):
                    for dc in range(style.get("columnSpan", 1)):
                        if dr or dc:
                            out[(r + dr, c + dc)] = (r, c)
        return out

    def _cell_style(self, table: int, row: int, column: int) -> dict:
        return self.chars[self.grid(table)[row][1 + column]][1]["tableCellStyle"]

    def _heads(self, table: int) -> list[tuple[int, int, dict]]:
        """Each merged cell of the table, by its row and column, and its style."""
        out = []
        for r, own in enumerate(self.grid(table)):
            for c, cell in enumerate(own[1:]):
                style = self.chars[cell][1]["tableCellStyle"]
                if style.get("rowSpan", 1) > 1 or style.get("columnSpan", 1) > 1:
                    out.append((r, c, style))
        return out

    @staticmethod
    def _spanned(style: dict, rows: int, columns: int) -> dict:
        made = copy.deepcopy(style)
        made["tableCellStyle"]["rowSpan"] = rows
        made["tableCellStyle"]["columnSpan"] = columns
        return made

    def _carry(self, table: int, old: tuple[int, int], new: tuple[int, int], spans) -> None:
        """The merged cell at ``old`` moved to ``new``, a cell it covers, its paragraphs in place
        of that cell's, each keeping only the members its named style does not give (`_left`),
        spanning ``spans`` rows and columns and keeping of its own style only what differs from a
        new cell's. Measured 2026-11-09: a cell of a new table's style held its spans alone, one
        given a red background and a left padding of 9 PT kept both, and one given a right
        padding of 5 PT and a top alignment, as a new cell has, lost them."""
        grid = self.grid(table)
        source, target = grid[old[0]][1 + old[1]], grid[new[0]][1 + new[1]]
        end, target_end = self._cell_end(source), self._cell_end(target)
        moved = self.chars[source + 1 : end]
        props = [
            p | {"paragraphStyle": _left(p["paragraphStyle"], _named(p))}
            for p in self.paragraphs[
                self._paragraph_of(source + 1) : self._paragraph_of(end - 1) + 1
            ]
        ]
        blank = new_table(1, 1)["table"]["tableRows"][0]["tableCells"][0]["tableCellStyle"]
        own = self.chars[source][1]["tableCellStyle"]
        kept = {
            k: copy.deepcopy(v)
            for k, v in own.items()
            if k not in ("rowSpan", "columnSpan") and blank.get(k) != v
        }
        first, last = self._paragraph_of(target + 1), self._paragraph_of(target_end - 1)
        self.chars[target + 1 : target_end] = moved
        self.paragraphs[first : last + 1] = props
        self.chars[target][1]["tableCellStyle"] = {"rowSpan": spans[0], "columnSpan": spans[1]} | {
            k: kept[k] for k in CELL_STYLE_ORDER if k in kept
        }

    def insert_row(self, table: int, row: int, column: int, below: bool) -> None:
        """A row above the merged cell the cell at ``row`` and ``column`` belongs to (`span`), or
        below its last row, each new cell made from the cell of that row in its column
        (`_blank_cell`) over one row. A merged cell the new row falls inside spans it too, its new
        cells covered, and one the new row falls beside gives the new cell in its first column its
        columns. Measured 2026-11-09 on a cell merged over two rows: a row below it from the merged
        cell or the cell it covers went under both, and a row below the row beside it went between
        them and was spanned; a row below a cell merged over two columns, and one above or below a
        cell merged over two rows and two columns, was merged over two columns, and one inside the
        latter held two covered cells."""
        head_row, _, rows_spanned, _ = self.span(table, row, column)
        at_row = head_row + rows_spanned if below else head_row
        source = at_row - 1 if below else at_row
        rows = self.grid(table)
        own = rows[source]
        chars = [(ROW, copy.deepcopy(self.chars[own[0]][1]), next(self._runs))]
        paragraphs: list[dict] = []
        for c, cell in enumerate(own[1:]):
            made, props = self._blank_cell(cell)
            first_row, first_column, spanned, columns = self.span(table, source, c)
            outside = not first_row < at_row < first_row + spanned
            columns = columns if outside and c == first_column else 1
            made[0] = (CELL, self._spanned(made[0][1], 1, columns), made[0][2])
            chars += made
            paragraphs += props
        for r, _, style in self._heads(table):
            if r < at_row < r + style.get("rowSpan", 1):
                style["rowSpan"] += 1
        at = rows[at_row][0] if at_row < len(rows) else self._closes(table)
        self._put(at, chars, paragraphs)

    def insert_column(self, table: int, row: int, column: int, right: bool) -> None:
        """A column left of the merged cell the cell at ``row`` and ``column`` belongs to, or right
        of its last column, as `insert_row` puts a row, its properties the column's it was made
        from. Measured 2026-11-09: a column right of a cell merged over two rows held a cell merged
        over two rows as well, as did one left or right of a cell merged over two rows and two
        columns, and one inside a cell merged over two columns was spanned and held covered
        cells."""
        _, head_column, _, columns_spanned = self.span(table, row, column)
        at_column = head_column + columns_spanned if right else head_column
        source = at_column - 1 if right else at_column
        styled = self.chars[table][1]["tableStyle"]["tableColumnProperties"]
        styled.insert(at_column, copy.deepcopy(styled[source]))
        grid = self.grid(table)
        spans = [self.span(table, r, source) for r in range(len(grid))]
        for _, c, style in self._heads(table):
            if c < at_column < c + style.get("columnSpan", 1):
                style["columnSpan"] += 1
        for r in reversed(range(len(grid))):
            own = grid[r]
            made, props = self._blank_cell(own[1 + source])
            first_row, first_column, rows, spanned = spans[r]
            outside = not first_column < at_column < first_column + spanned
            rows = rows if outside and r == first_row else 1
            made[0] = (CELL, self._spanned(made[0][1], rows, 1), made[0][2])
            at = own[1 + at_column] if at_column < len(own) - 1 else self._cell_end(own[-1])
            self._put(at, made, props)

    def delete_row(self, table: int, row: int, column: int) -> None:
        """Every row of the merged cell the cell at ``row`` and ``column`` belongs to, or the whole
        table with its last rows, and each merged cell over a deleted row spanning as many fewer,
        one whose first row goes moving to the first of its rows left (`_carry`). Measured
        2026-11-03, deleting both rows of a table left the paragraphs either side of it as they
        were; measured 2026-11-09, a row deleted from a cell merged over two rows, or from the cell
        it covered, took the table, and a row deleted beside one left it a row high, holding its
        paragraphs in the row left when the row deleted was its first, as did the first row of a
        cell merged over three rows or over two rows and two columns."""
        head_row, _, rows_spanned, _ = self.span(table, row, column)
        rows = self.grid(table)
        if rows_spanned == len(rows):
            self.delete(table, self._closes(table) + 1)
            return
        gone = range(head_row, head_row + rows_spanned)
        for r, c, style in self._heads(table):
            spanned = range(r, r + style.get("rowSpan", 1))
            if r not in gone:
                style["rowSpan"] -= len(set(spanned) & set(gone))
            elif spanned.stop > gone.stop:
                kept = (spanned.stop - gone.stop, style.get("columnSpan", 1))
                self._carry(table, (r, c), (gone.stop, c), kept)
        rows = self.grid(table)
        end = rows[gone.stop][0] if gone.stop < len(rows) else self._closes(table)
        self.delete(rows[head_row][0], end)

    def delete_column(self, table: int, row: int, column: int) -> None:
        """Every column of the merged cell the cell at ``row`` and ``column`` belongs to, or the
        whole table with its last columns, as `delete_row` deletes rows."""
        _, head_column, _, columns_spanned = self.span(table, row, column)
        rows = self.grid(table)
        if columns_spanned == len(rows[0]) - 1:
            self.delete(table, self._closes(table) + 1)
            return
        gone = range(head_column, head_column + columns_spanned)
        for r, c, style in self._heads(table):
            spanned = range(c, c + style.get("columnSpan", 1))
            if c not in gone:
                style["columnSpan"] -= len(set(spanned) & set(gone))
            elif spanned.stop > gone.stop:
                kept = (style.get("rowSpan", 1), spanned.stop - gone.stop)
                self._carry(table, (r, c), (r, gone.stop), kept)
        for own in reversed(self.grid(table)):
            first = own[1 + gone.start]
            self.delete(
                first, own[1 + gone.stop] if gone.stop < len(own) - 1 else self._cell_end(own[-1])
            )
        del self.chars[table][1]["tableStyle"]["tableColumnProperties"][gone.start : gone.stop]

    def _region(self, table: int, cells: list[tuple[int, int]]) -> list[tuple[int, int]]:
        """``cells`` with every cell of each merged cell one of them belongs to, row by row."""
        out = set()
        for r, c in cells:
            head_row, head_column, rows_spanned, columns_spanned = self.span(table, r, c)
            out |= {
                (head_row + dr, head_column + dc)
                for dr in range(rows_spanned)
                for dc in range(columns_spanned)
            }
        return sorted(out)

    def style_cells(self, table: int, cells: list[tuple[int, int]], stated: dict) -> None:
        """``stated``'s `TableCellStyle` members set on ``cells`` and on every cell of a merged
        cell among them, each one None taken off, cell by cell along each row. A border set on one
        cell is set on the cell beside it across that edge as well, so the cell after a shared
        edge has the last word. Measured 2026-11-09: a cell's right border was its right
        neighbour's left, a whole table given four borders kept the left and top borders on its
        inner edges, and styling the cell a merged cell covered styled the merged cell too."""
        rows = self.grid(table)
        width = len(rows[0]) - 1
        for r, c in self._region(table, cells):
            restate(self.chars[rows[r][1 + c]][1]["tableCellStyle"], stated, CELL_STYLE_ORDER)
            for key, (dr, dc, other) in _FACING.items():
                if key in stated and 0 <= r + dr < len(rows) and 0 <= c + dc < width:
                    neighbour = self.chars[rows[r + dr][1 + c + dc]][1]["tableCellStyle"]
                    restate(neighbour, {other: copy.deepcopy(stated[key])}, CELL_STYLE_ORDER)

    def merge_cells(self, table: int, row: int, column: int, rows: int, columns: int) -> None:
        """The cells ``rows`` by ``columns`` from the one at ``row`` and ``column`` merged into it.
        Measured 2026-11-09: the first cell spans them; the paragraphs of every other cell, unless
        it holds only an empty paragraph, move into it, row by row, each keeping only the members
        its named style does not give (`_left`), and the first cell's own empty paragraph goes when
        another's come; a cell they left holds an empty paragraph of its last one's style as normal
        text, its newline's style and its `headingId` kept; and a merged row of no minimum height
        takes 10 PT over the largest font size in its cells, 21 PT for normal text and 26 PT beside
        a HEADING_2."""
        grid = self.grid(table)
        region = [(r, c) for r in range(row, row + rows) for c in range(column, column + columns)]
        for r in range(row, row + rows):
            style = self.chars[grid[r][0]][1]["tableRowStyle"]
            if not style.get("minRowHeight", {}).get("magnitude"):
                sizes = [self._font_size(grid[r][1 + c]) for c in range(column, column + columns)]
                height = {"magnitude": 10 + max(sizes), "unit": "PT"}
                restate(style, {"minRowHeight": height}, ROW_STYLE_ORDER)
        for r, c in region:
            cell = self._cell_style(table, r, c)
            cell["rowSpan"] = cell["columnSpan"] = 1
        head = self._cell_style(table, row, column)
        head["rowSpan"], head["columnSpan"] = rows, columns
        moved: list[tuple[str, dict, int]] = []
        props: list[dict] = []
        for r, c in reversed(region[1:]):
            cell = self.grid(table)[r][1 + c]
            end = self._cell_end(cell)
            if end - cell == 2 and self.chars[cell + 1][0] == "\n":
                continue
            first, last = self._paragraph_of(cell + 1), self._paragraph_of(end - 1)
            kept = self.paragraphs[last]
            left = copy.deepcopy(kept)
            left.pop("bullet", None)
            left["paragraphStyle"] = left["paragraphStyle"] | {"namedStyleType": "NORMAL_TEXT"}
            newline = self.chars[end - 1]
            moved[:0] = self.chars[cell + 1 : end]
            props[:0] = [
                p | {"paragraphStyle": _left(p["paragraphStyle"], _named(p))}
                for p in self.paragraphs[first : last + 1]
            ]
            self.chars[cell + 1 : end] = [(newline[0], newline[1], next(self._runs))]
            self.paragraphs[first : last + 1] = [left]
        if not moved:
            return
        cell = self.grid(table)[row][1 + column]
        end = self._cell_end(cell)
        at = self._paragraph_of(end)
        if end - cell == 2 and self.chars[cell + 1][0] == "\n":
            del self.chars[cell + 1]
            del self.paragraphs[at - 1]
            end, at = end - 1, at - 1
        self.chars[end:end] = moved
        self.paragraphs[at:at] = props

    def _font_size(self, cell: int) -> int | float:
        """The largest font size of the text in the cell at ``cell``: each character's own, or its
        paragraph's named style's."""
        out: int | float = 0
        for pos in range(cell + 1, self._cell_end(cell)):
            c, style, _ = self.chars[pos]
            if c in _STRUCTURE:
                continue
            named = _resolved(self._named(self._paragraph_of(pos)))
            size = style.get("fontSize", named.get("fontSize", {})).get("magnitude", 0)
            out = max(out, size)
        return out

    def unmerge_cells(self, table: int, cells: list[tuple[int, int]]) -> None:
        """Each merged cell ``cells`` meets split back into its cells, which keep the content they
        hold: measured 2026-11-09, the paragraphs a merge moved stayed in the first cell, and the
        rows kept the height the merge gave them."""
        for r, c in {self.span(table, r, c)[:2] for r, c in cells}:
            cell = self._cell_style(table, r, c)
            cell["rowSpan"] = cell["columnSpan"] = 1

    def pin_header_rows(self, table: int, count: int) -> None:
        """The first ``count`` rows marked as the table's header, and every row a merged cell among
        them spans, and the rest not: measured 2026-11-09, `tableHeader: true` on each, both rows
        of a cell merged over rows 0 and 1 for a count of 1, and a row inserted above or below a
        header row was one too (`insert_row` copies it)."""
        spans = {
            (row, row + rows)
            for row, _, rows, _ in (self.span(table, *cell) for cell in self.merged(table))
        }
        while reach := [end for start, end in spans if start < count < end]:
            count = max(reach)
        for r, own in enumerate(self.grid(table)):
            style = self.chars[own[0]][1]["tableRowStyle"]
            style.pop("tableHeader", None)
            if r < count:
                style["tableHeader"] = True
            ordered = {k: style[k] for k in ROW_STYLE_ORDER if k in style}
            style.clear()
            style.update(ordered)

    def style_rows(self, table: int, rows: list[int], stated: dict) -> None:
        """``stated``'s `TableRowStyle` members set on each of ``rows``, every row for none, each
        one None taken off."""
        grid = self.grid(table)
        for r in rows or range(len(grid)):
            style = self.chars[grid[r][0]][1]["tableRowStyle"]
            restate(style, stated, ROW_STYLE_ORDER)

    def style_columns(self, table: int, columns: list[int], stated: dict) -> None:
        """``stated``'s `TableColumnProperties` members set on each of ``columns``, every column
        for none, each one None taken off."""
        props = self.chars[table][1]["tableStyle"]["tableColumnProperties"]
        for c in columns or range(len(props)):
            restate(props[c], stated, COLUMN_PROPERTIES_ORDER)

    def insert_section_break(self, pos: int, section_type: str) -> None:
        """A newline before the character at ``pos``, as `insertText` inserts one, and a section
        break of ``section_type`` after it. Measured 2026-11-09: at 1 of `ab` an empty paragraph,
        the break and `ab`; at 3 `ab`, the break and an empty paragraph; inside a bold heading both
        halves bold headings; at the body's end the break and an empty paragraph after it; at the
        start of a list item an empty paragraph indented as the item and in no list, the first
        item's, a nested one's and the last one's alike; and the break's `sectionStyle` its type
        beside a blank Doc's."""
        at_start = self._starts_paragraph(pos)
        self.insert(pos, "\n")
        if at_start:
            p = self._paragraph_of(pos)
            self.paragraphs[p] = {k: v for k, v in self.paragraphs[p].items() if k != "bullet"}
        style = {"sectionStyle": {**_DEFAULTS["sectionStyle"], "sectionType": section_type}}
        if self.ranges:
            self._inserted(self._units(pos + 1), 1)
        self.chars.insert(pos + 1, (SECTION, style, next(self._runs)))

    def sections(self) -> list[dict]:
        """Each section's `sectionStyle`, by the index its break stands at: the body's first at 0,
        then each `SECTION`."""
        out = [(0, self._section["sectionBreak"]["sectionStyle"])] if self._section else []
        out += [
            (self._units(pos), style["sectionStyle"])
            for pos, (c, style, _) in enumerate(self.chars)
            if c == SECTION
        ]
        return out

    def bullet(self, p: int) -> dict | None:
        return self.paragraphs[p].get("bullet")

    def find(self, text: str, *, match_case: bool, regex: bool) -> list[tuple[int, int]]:
        """Each match of ``text``, left to right, as the ``[start, end)`` characters it replaces,
        compared as `_fold` folds them: measured, a match may cross paragraphs, `aa` matches `aaa`
        once, and without `matchCase` the comparison is `_caseless` (`STRASSE` matching `straße`).
        A match is counted however much of a character it covers, and one that covers part of a
        character's fold reaches as `_unfold` says, so two ranges may overlap: measured, `s` in
        `ßs` was three matches. A regular expression reads as `_java_pattern` says, and one that
        does not compile matches nothing; an empty match takes the character it stands before,
        measured on `z*`, which replaced every character of a Doc, and the search goes on one
        character after it, as Java's does: measured, `a??` in `aa` was three matches. A search
        that folds to nothing matches nothing. The text before a table, each of its cells and the
        text after it are searched apart: measured 2026-11-03, no character was read at a table's
        index, and `\\A` and `\\z` matched at the ends of each."""
        needle = _fold(text)[0]
        if not needle:
            return []
        pattern = None
        if regex:
            java = _java_pattern(needle, match_case)
            flags = _REGEX_FLAGS | (0 if match_case else _REGEX_CASELESS)
            try:
                pattern = None if java is None else _REGEX.compile("(?-f)" + java, flags)
            except _REGEX.error:
                return []
            if pattern is None:
                return []
        out: list[tuple[int, int]] = []
        start = 0
        for pos in range(len(self.chars) + 1):
            if pos == len(self.chars) or self.chars[pos][0] in _STRUCTURE:
                if pos > start:
                    out += self._find_in(start, pos, needle, match_case, pattern)
                start = pos + 1
        return out

    def _find_in(
        self, start: int, stop: int, needle: str, match_case: bool, pattern
    ) -> list[tuple[int, int]]:
        whole, owner = self._whole(start, stop)
        folded, spans = _fold(whole)
        found: list[tuple[int, int]] = []
        if pattern is not None:
            at = 0
            while at <= len(folded) and (m := pattern.search(folded, at)):
                if m.start() < len(folded):
                    found.append((m.start(), max(m.end(), m.start() + 1)))
                at = m.end() + (m.end() == m.start())
        else:
            if not match_case:
                folded, needle = (
                    "".join(map(_caseless, folded)),
                    "".join(map(_caseless, needle)),
                )
            at = folded.find(needle)
            while at >= 0:
                found.append((at, at + len(needle)))
                at = folded.find(needle, at + len(needle))
        return [
            (owner[begin], owner[finish])
            for begin, finish in (_unfold(spans, start, end) for start, end in found)
        ]

    def _whole(self, start: int, stop: int) -> tuple[str, list[int]]:
        """The characters ``[start, stop)`` with each character a style split whole again (`cut`),
        as `replaceAllText` reads them (measured 2026-11-03, it matched an emoji whose halves were
        runs apart), and the position of each of them, then ``stop``."""
        text: list[str] = []
        owner: list[int] = []
        for pos in range(start, stop):
            c = self.chars[pos][0]
            if "\udc00" <= c <= "\udfff" and text and "\ud800" <= text[-1] <= "\udbff":
                text[-1] = _paired(text[-1] + c)
                continue
            text.append(c)
            owner.append(pos)
        return "".join(text), owner + [stop]

    def replace(self, matches: list[tuple[int, int]], text: str, found: bool = True) -> None:
        """Each match replaced by ``text`` in the style of its first character, measured on matches
        starting either side of a bold run's edge, and an empty one by nothing. The last newline of
        what a match is found in (`find`) stays: a match ending with it keeps it after the
        replacement, measured on `last\\n` and on `\\n` at a body's end, and on 2026-11-03 at a
        cell's end and before a table, where `\\n\\n` became the replacement and a newline. A
        range that was not ``found`` is replaced whole.

        Ranges that overlap are replaced one at a time from the last, each over what the ones after
        it left: measured, `a` in `aæ` replaced both characters by one `R`. Otherwise, one pass
        from the last match to the first, each a delete and an insert as `delete` and
        `insert` make them, with what follows the match already built: the characters and
        paragraphs after the cut are kept back to front, so a replace costs the body's length once
        rather than once per match."""
        if any(a[1] > b[0] for a, b in itertools.pairwise(matches)):
            for start, end in reversed(matches):
                style = self._first_style(start)
                end = min(end, self._lasts()[start]) if found else end
                if end > start:
                    self.delete(start, end)
                if text:
                    self.insert(start, text, style)
            return
        last = self._lasts() if found else [len(self.chars)] * len(self.chars)
        matches = [
            (start, min(end, last[start])) if start != end else (start, end)
            for start, end in matches
        ]
        self._drop_footnotes(matches)
        spans = []
        if self.ranges:
            units = list(
                itertools.accumulate((utf16_len(c) for c, *_ in self.chars), initial=self.base)
            )
            spans = [(units[start], units[end]) for start, end in matches if start != end]
        newlines = list(itertools.accumulate((c == "\n" for c, *_ in self.chars), initial=0))
        cut = len(self.chars)
        tail: list[list[tuple[str, dict, int]]] = []  # chunks, the last one first in the body
        tail_paragraphs: list[dict] = []  # back to front: the paragraph holding the cut last
        for start, end in reversed(matches):
            if start == end and start != last[start]:
                continue
            tail.append(self.chars[end:cut])
            tail_paragraphs += reversed(self.paragraphs[newlines[end] : newlines[cut]])
            cut = start
            at_start = self._starts_paragraph(start)
            if end > start:
                joined = newlines[end] - newlines[start]
                if joined and not at_start:
                    tail_paragraphs[-1] = self.paragraphs[newlines[start]]
                if start:
                    _join_runs(self.chars[start - 1], ((chunk, 0) for chunk in reversed(tail)))
            if not text:
                continue
            style = self._first_style(start)
            before = self._before(start)
            after = next(chunk[0] for chunk in reversed(tail) if chunk)
            run = self._run_between(before, after, style, at_start)
            own = tail_paragraphs.pop()
            made = [self._split_style(own) for _ in range(text.count("\n"))]
            tail_paragraphs += reversed([*made, own] if at_start else [own, *made])
            tail.append([(c, style, run) for c in text])
        tail.append(self.chars[:cut])
        tail_paragraphs += reversed(self.paragraphs[: newlines[cut]])
        self.chars = [c for chunk in reversed(tail) for c in chunk]
        self.paragraphs = tail_paragraphs[::-1]
        for start, end in reversed(spans):
            self._replaced(start, end, utf16_len(text))

    def _lasts(self) -> list[int]:
        """For each character, the last of the text it is searched in (`find`): the newline before
        the next table character, or the segment's last."""
        out = [0] * len(self.chars)
        last = len(self.chars) - 1
        for pos in range(len(self.chars) - 1, -1, -1):
            if self.chars[pos][0] in _STRUCTURE:
                last = pos - 1
            out[pos] = last
        return out

    def content(self) -> list[dict]:
        """What is stored back, one `textRun` per run in each paragraph and an element of its own
        for each footnote reference and page break."""
        out = [self._section] if self._section else []
        elements: list[dict] = []
        notes = iter(self.footnotes)
        held = None  # the run the last text element is
        p = 0
        into = [out]  # the content each paragraph goes into, a cell's while one is open
        tables: list[list] = []  # each table open, and whether one of its cells is
        for c, style, run in self.chars:
            if c == SECTION:
                into[-1].append({"sectionBreak": style})
                continue
            if c in _STRUCTURE:
                if c == TABLE:
                    made = {"table": {"tableRows": [], "tableStyle": style["tableStyle"]}}
                    into[-1].append(made)
                    tables.append([made, False])
                    continue
                made, cell_open = tables[-1]
                if cell_open:
                    into.pop()
                tables[-1][1] = False
                rows = made["table"]["tableRows"]
                if c == ROW:
                    rows.append({"tableCells": [], "tableRowStyle": style["tableRowStyle"]})
                elif c == CELL:
                    cell = {"content": [], "tableCellStyle": style["tableCellStyle"]}
                    rows[-1]["tableCells"].append(cell)
                    into.append(cell["content"])
                    tables[-1][1] = True
                else:
                    tables.pop()
                continue
            if c == FOOTNOTE:
                ref = {"footnoteId": next(notes), "textStyle": style}
                elements.append({"footnoteReference": ref})
                held = None
            elif c == PAGE_BREAK:
                elements.append({"pageBreak": {"textStyle": style}})
                held = None
            elif held == run:
                elements[-1]["textRun"]["content"] += c
            else:
                elements.append({"textRun": {"content": c, "textStyle": style}})
                held = run
            if c == "\n":
                into[-1].append({"paragraph": {"elements": elements, **self.paragraphs[p]}})
                elements, held, p = [], None, p + 1
        return out


class Document:
    """A stored document opened for a write: its tab tree, and each body, header, footer or
    footnote a request reaches opened as a :class:`Body` once and kept open until :meth:`stored`
    writes them back."""

    def __init__(self, file_id: str, stored: dict, revision: int):
        self.file_id = file_id
        self.revision = revision
        self.tabs: list[dict] = copy.deepcopy(stored["tabs"])
        # whether the Doc has held more than one tab, which keeps a lone tab's default title in
        # what Drive's search reads (`document_text`)
        self.tabbed = stored.get("tabbed", False)
        self._open: dict[tuple[str, str], Body] = {}
        self._made = itertools.count()
        self._headings = itertools.count(1)
        # the requests `routers.google_docs.docs_batch_update` counts as no write when they are all
        # a batch holds
        self.unchanged = 0
        # each tab's `Body.previous` (`note`)
        self.previous: dict[str, Previous] = {}

    def flat(self) -> list[dict]:
        return [tab for tab, *_ in walk(self.tabs)]

    def tab(self, tab_id: str | None) -> dict | None:
        """The tab ``tab_id`` names, the first tab for none (measured 2026-11-02: a location with
        no or an empty `tabId` wrote the first tab, whatever its id)."""
        if not tab_id:
            return self.tabs[0]
        return next((t for t in self.flat() if t["tabProperties"]["tabId"] == tab_id), None)

    def kind(self, tab: dict, segment: str) -> str | None:
        """Whether ``segment`` names the tab's ``header``, ``footer`` or a ``footnote``, ``body``
        for the empty id, or None for none of them."""
        if not segment:
            return "body"
        for kind in ("header", "footer", "footnote"):
            if segment in tab[f"{kind}s"]:
                return kind
        return None

    def open(self, tab: dict, segment: str = "") -> Body:
        key = (tab["tabProperties"]["tabId"], segment)
        if key not in self._open:
            kind = self.kind(tab, segment)
            content = tab["body"] if kind == "body" else tab[f"{kind}s"][segment]
            body = Body(self.file_id, content, self.revision, self._headings)
            body.ranges = [r for r in self.ranges(tab) if r.get("segmentId", "") == segment]
            body.previous, body.key = self.previous.get(key[0], (None, None, None)), key
            body.tab = tab
            self._open[key] = body
        return self._open[key]

    def note(self, kind: str, index: int | None, key: tuple[str, str]) -> None:
        """Keep the request just applied, of ``kind`` at ``index`` in the tab and segment ``key``
        (`Previous`), as the one before the next in that tab, for each of the tab's segments open
        and each opened later (`Body.previous`)."""
        self.previous[key[0]] = (kind, index, key)
        for body in self._open.values():
            if body.key[0] == key[0]:
                body.previous = self.previous[key[0]]

    @staticmethod
    def ranges(tab: dict) -> list[dict]:
        return [r for named in tab["namedRanges"] for r in named["ranges"]]

    def add_range(self, tab: dict, segment: str, name: str, start: int, end: int) -> str:
        """A named range of ``[start, end)`` in the tab's ``segment``, and its id."""
        made = self.new_id(segment_id)
        where = ({"segmentId": segment} if segment else {}) | {"startIndex": start, "endIndex": end}
        tab["namedRanges"].append({"namedRangeId": made, "name": name, "ranges": [where]})
        key = (tab["tabProperties"]["tabId"], segment)
        if key in self._open:
            self._open[key].ranges.append(where)
        return made

    def forget(self, tab: dict, named: dict) -> None:
        """Stop moving the ranges of ``named``, a named range taken out of ``tab``."""
        gone = {id(r) for r in named["ranges"]}
        for (tid, _), body in self._open.items():
            if tid == tab["tabProperties"]["tabId"]:
                body.ranges = [r for r in body.ranges if id(r) not in gone]

    def replace_range(self, tab: dict, named: dict, text: str, sent: str) -> None:
        """The text of ``named``'s range replaced by ``text``, styled as the character it replaces
        first; the range then covers ``text`` alone, or is gone with an empty one. Measured
        2026-11-03: a range from a bold run took `NEW` bold, `x\ny` split its paragraph and stayed
        over both lines, and the range's length is that of the text as ``sent``, before `STRIPPED`
        (`a\x01b` left `ab` and a range of three)."""
        self.forget(tab, named)
        [first] = named["ranges"]
        body = self.open(tab, first.get("segmentId", ""))
        start = first["startIndex"]
        pos = body.cut(start)
        body.replace([(pos, body.cut(first["endIndex"]))], text, found=False)
        first["endIndex"] = start + utf16_len(sent)
        body.ranges.append(first)

    def heading_ids(self, tab: dict) -> set[str]:
        """Every `headingId` in ``tab`` as this write has left it."""
        out = set()
        for segment in [""] + [s for k in ("headers", "footers", "footnotes") for s in tab[k]]:
            key = (tab["tabProperties"]["tabId"], segment)
            if key in self._open:
                styles = [p["paragraphStyle"] for p in self._open[key].paragraphs]
            else:
                content = tab["body"] if not segment else self._segment(tab, segment)
                styles = [p.get("paragraphStyle", {}) for p in paragraphs_of(content)]
            out |= {s["headingId"] for s in styles if "headingId" in s}
        return out

    def _segment(self, tab: dict, segment: str) -> list[dict]:
        return tab[f"{self.kind(tab, segment)}s"][segment]

    @staticmethod
    def document_style(tab: dict) -> dict:
        """The tab's `documentStyle` as a write leaves it, without its header's and footer's ids."""
        return copy.deepcopy(tab.get("documentStyle") or _DEFAULTS["documentStyle"])

    def set_document_style(self, tab: dict, stated: dict) -> None:
        """``stated``'s `DocumentStyle` members set on the tab, each one None taken off."""
        style = self.document_style(tab)
        restate(style, stated, DOCUMENT_STYLE_ORDER)
        tab["documentStyle"] = style

    @staticmethod
    def set_named_style(
        tab: dict, named: str, text: dict, paragraph: dict, text_whole: bool, paragraph_whole: bool
    ) -> None:
        """The tab's named style ``named`` given ``text`` and ``paragraph``, each member None taken
        off, a style named whole first emptied: its paragraph style to `NORMAL_TEXT` and a
        direction, as real kept one replaced (measured 2026-11-09)."""
        styles = tab.setdefault("namedStyles", named_styles())
        own = next(s for s in styles["styles"] if s["namedStyleType"] == named)
        if text_whole:
            own["textStyle"] = {}
        if paragraph_whole:
            own["paragraphStyle"] = {"namedStyleType": "NORMAL_TEXT"}
        restate(own["textStyle"], text, TEXT_STYLE_ORDER)
        para = own["paragraphStyle"]
        restate(para, paragraph, PARAGRAPH_STYLE_ORDER)
        if paragraph_whole:
            para.setdefault("direction", "LEFT_TO_RIGHT")
            restate(para, {}, PARAGRAPH_STYLE_ORDER)

    def new_list(self, tab: dict, levels: list[dict]) -> str:
        made = self.new_id(segment_id)
        tab["lists"][made] = {"listProperties": {"nestingLevels": copy.deepcopy(levels)}}
        return made

    def segments(self, tab: dict) -> list[Body]:
        """The tab's body, header, footer and footnotes, each opened."""
        ids = [""] + [sid for kind in ("headers", "footers", "footnotes") for sid in tab[kind]]
        return [self.open(tab, sid) for sid in ids]

    def settle(self) -> None:
        """Drop each footnote whose reference a write removed, and each named range a write left
        empty or whose header, footer or footnote is gone, so a later request in the batch no
        longer finds it."""
        for tab in self.flat():
            key = (tab["tabProperties"]["tabId"], "")
            if key in self._open:
                kept = set(self._open[key].footnotes)
                for fid in [f for f in tab["footnotes"] if f not in kept]:
                    del tab["footnotes"][fid]
                    self._open.pop((key[0], fid), None)

            def lives(r: dict) -> bool:
                return r["endIndex"] > r["startIndex"] and self.kind(tab, r.get("segmentId", ""))

            for named in tab["namedRanges"]:
                named["ranges"] = [r for r in named["ranges"] if lives(r)]
            tab["namedRanges"] = [n for n in tab["namedRanges"] if n["ranges"]]
            for (tid, _), body in self._open.items():
                if tid == key[0]:
                    body.ranges = [r for r in body.ranges if lives(r)]

    def new_id(self, make) -> str:
        """An id ``make`` draws from this write, one no tab, header, footer, footnote, list or named
        range has."""
        taken = {t["tabProperties"]["tabId"] for t in self.flat()}
        taken |= {
            s
            for t in self.flat()
            for k in ("headers", "footers", "footnotes", "lists")
            for s in t[k]
        }
        taken |= {n["namedRangeId"] for t in self.flat() for n in t["namedRanges"]}
        while (made := make(self.file_id, f"r{self.revision}.{next(self._made)}")) in taken:
            pass
        return made

    def parent(self, tab: dict) -> dict | None:
        return next((p for t, p, _ in walk(self.tabs) if t is tab), None)

    def siblings(self, parent: dict | None) -> list[dict]:
        return parent["childTabs"] if parent else self.tabs

    def place(self, tab: dict, parent: dict | None, index: int | None, new: bool = False) -> None:
        """Put ``tab`` under ``parent`` (None for the root) before the sibling now at ``index``,
        or last. Measured 2026-11-02: a root tab moved from 0 to 4 among four became the last and
        from 1 to 2 stayed where it was."""
        siblings = self.siblings(parent)
        if not new:
            old = self.siblings(self.parent(tab))
            at = next(i for i, t in enumerate(old) if t is tab)
            old.pop(at)
            if old is siblings and index is not None and index > at:
                index -= 1
        siblings.insert(len(siblings) if index is None else min(index, len(siblings)), tab)

    def remove(self, tab: dict) -> None:
        """Take ``tab`` out of the tree, its child tabs with it."""
        gone = {t["tabProperties"]["tabId"] for t, *_ in walk([tab])}
        siblings = self.siblings(self.parent(tab))
        siblings.pop(next(i for i, t in enumerate(siblings) if t is tab))
        for key in [k for k in self._open if k[0] in gone]:
            del self._open[key]

    def stored(self) -> dict:
        for tab in self.flat():
            for (tid, sid), body in self._open.items():
                if tid != tab["tabProperties"]["tabId"]:
                    continue
                kind = self.kind(tab, sid)
                if kind == "body":
                    tab["body"] = body.content()
                elif kind is not None:
                    tab[f"{kind}s"][sid] = body.content()
        tabbed = self.tabbed or len(self.flat()) > 1
        return {"tabs": self.tabs, **({"tabbed": True} if tabbed else {})}


# --- a document as Drive's `files.export` renders it ----------------------------------------------
#
# Measured against Drive v3 from 2026-10-30 to 2026-11-03, as a Workspace member exporting Docs it
# wrote through `documents.batchUpdate`, each holding only what a corpus may state.

# The `#`s a paragraph of each named style opens with in Markdown.
_MARKDOWN_LEVEL = {"TITLE": 1, "SUBTITLE": 2, **{f"HEADING_{n}": n for n in range(1, 7)}}

# Each named style's own text style, which its paragraphs' runs take where they state nothing:
# HEADING_6's italic is Markdown's `*`.
_TEXT_STYLES = {s["namedStyleType"]: s["textStyle"] for s in _DEFAULTS["namedStyles"]["styles"]}
# Where `_export_parts` puts the text styles of a tab whose named styles a write changed, on each of
# its paragraphs, for `_named_text`.
_NAMED_TEXT = "_namedText"


def _named_text(paragraph: dict) -> dict:
    """The text style a paragraph's named style gives its runs in an export: a blank Doc's, or
    for a tab whose named styles a write changed, its own over its tab's normal text's. Measured
    2026-11-09: normal text made bold wrote `**ab**`, and a HEADING_1 made italic beside it
    `# ***cd***`."""
    styles = paragraph.get(_NAMED_TEXT)
    named = _named(paragraph)
    if styles is None:
        return _TEXT_STYLES.get(named, {})
    return {**styles["NORMAL_TEXT"], **styles.get(named, {})}


_PARAGRAPH_STYLES = {
    s["namedStyleType"]: {k: v for k, v in s["paragraphStyle"].items() if k != "namedStyleType"}
    for s in _DEFAULTS["namedStyles"]["styles"]
}

# The space separators a plain export keeps: a figure space and a narrow no-break space. Every other
# one, U+2028 and U+2029 among them, is a space.
_KEPT_SPACES = "\u2007\u202f"

# What a plain export trims from both ends: every character up to the space, as Java's `trim`.
_TRIMMED = "".join(map(chr, range(0x21)))


def _paragraph_runs(paragraph: dict, note=None) -> list[tuple[str, dict]]:
    """A paragraph's runs without the newline that ends it, a page break as `PAGE_BREAK` and a
    footnote reference as ``note`` writes its footnote's id, or as `FOOTNOTE`."""
    runs = []
    for pe in paragraph["elements"]:
        if "textRun" in pe:
            runs.append((pe["textRun"]["content"], shown(pe["textRun"].get("textStyle", {}))))
        elif "footnoteReference" in pe:
            ref = pe["footnoteReference"]
            runs.append((note(ref["footnoteId"]) if note else FOOTNOTE, shown(ref["textStyle"])))
        else:
            runs.append((PAGE_BREAK, shown(pe["pageBreak"]["textStyle"])))
    text, style = runs[-1]
    runs[-1] = (text.removesuffix("\n"), style)
    return [r for r in runs if r[0]]


def _spans(paragraph: dict) -> list[tuple[str, dict]]:
    """A paragraph's runs with neighbours of one text style joined, its page breaks left out. A
    `documents.batchUpdate` insert beside a link leaves two such runs, and Markdown escapes them as
    one. A text style the paragraph's named style sets to the same value (HEADING_6's italic) is
    left out first, as real's body leaves it out: on 2026-11-01 an unstyled space and an italic tab
    in a HEADING_6 read back as one unstyled run."""
    named = _named_text(paragraph)
    out: list[tuple[str, dict]] = []
    for text, style in _paragraph_runs(paragraph):
        text = text.replace(PAGE_BREAK, "")
        if not text:
            continue
        style = {k: v for k, v in style.items() if named.get(k) != v}
        if out and out[-1][1] == style:
            out[-1] = (out[-1][0] + text, style)
        else:
            out.append((text, style))
    return [(_served_text(text), style) for text, style in out]


def _named(paragraph: dict) -> str:
    return paragraph.get("paragraphStyle", {}).get("namedStyleType", "NORMAL_TEXT")


def _plain_char(c: str) -> str:
    if c == "\x0b":
        return "\r\n"
    if c == "\t":
        return " " * 8
    if unicodedata.category(c) in ("Zs", "Zl", "Zp") and c not in _KEPT_SPACES:
        return " "
    return c


def _after_break(text: str) -> str:
    """One run's text without the separator right after each of its vertical tabs: a space, line or
    paragraph separator but a no-break one. Measured 2026-10-31: U+0020, U+1680, U+2002, U+200A,
    U+205F, U+3000, U+2028 and U+2029 dropped, one at a time; U+00A0, U+2007, U+202F, a tab, U+200B,
    U+FEFF and U+0085 kept, and so is a separator starting the next run, of one text style or
    not."""
    return "".join(
        c
        for i, c in enumerate(text)
        if not (i and text[i - 1] == "\x0b" and _plain_char(c) == " " and c != "\xa0")
    )


def _lead_breaks(paragraph: dict) -> list[tuple[int, int]]:
    """The CRLFs a plain export adds for the runs a paragraph starts with that hold nothing but
    vertical tabs once `_after_break` drops the separators after them, as pairs: how many of the
    paragraph's vertical tabs they follow, and how many they are: one for each such run another run
    follows, and one for each such run that is a link. Real's answers on 2026-11-01 match it on
    paragraphs starting with one to three runs of vertical tabs, before text or alone, in
    NORMAL_TEXT, TITLE and SUBTITLE, and on ones starting with runs of a vertical tab and a space,
    U+3000, a tab, U+00A0 or two spaces, or a space and a vertical tab. A footnote reference and a
    page break are runs of their own, and a page break is no run that follows, measured 2026-11-03:
    a vertical tab then a reference of one text style took the CRLF of two runs, a vertical tab then
    a page break none, and a vertical-tab link then a page break its link's one, before the rule."""
    named = _named_text(paragraph)
    runs: list[tuple[str, dict]] = []
    for text, style in _paragraph_runs(paragraph):
        style = {k: v for k, v in style.items() if named.get(k) != v}
        if runs and runs[-1][1] == style and {text, runs[-1][0]}.isdisjoint(_ELEMENTS):
            runs[-1] = (runs[-1][0] + text, style)
        else:
            runs.append((text, style))
    out, tabs = [], 0
    for i, (text, style) in enumerate(runs):
        if text == PAGE_BREAK:
            continue
        if _after_break(text).strip("\x0b"):
            break
        tabs += text.count("\x0b")
        follows = i + 1 < len(runs) and runs[i + 1][0] != PAGE_BREAK
        if follows or "link" in style:
            out.append((tabs, follows + ("link" in style)))
    return out


def _with_lead_breaks(text: str, leads: list[tuple[int, int]]) -> str:
    """``text`` with each of `_lead_breaks`' CRLFs after the vertical tab it counts."""
    out, tabs = "", 0
    for c in text:
        out += c
        tabs += c == "\x0b"
        while leads and leads[0][0] == tabs:
            out += "\x0b" * leads.pop(0)[1]
    return out


# What a plain export writes for a page break, on a line of its own, and before the footnotes.
_RULE = "_" * 16


def _page_breaks(text: str, bare: str, heading: bool) -> str:
    """A paragraph's text with each page break a `_RULE` line: measured 2026-11-02, `ab`, a page
    break and `cd` were `ab`, the rule and `cd` on three lines; a page break opening a paragraph
    starts no line before it, and one closing a paragraph that holds text ends none after it, while
    the last of a paragraph holding page breaks alone ends a line after it, which `_plain_lines`
    doubles outside a HEADING_n and drops in one; measured 2026-11-03, two page breaks alone were
    two rules with no line between them. A page break with nothing but vertical tabs between it and
    the paragraph's start or the page break before it starts no line either, in a HEADING_n, or
    outside one once text comes before those vertical tabs: measured 2026-11-03, a vertical tab, a
    page break and `cd` in a HEADING_2 were an empty line, the rule and `cd` on three lines, and
    `ab`, a page break, a vertical tab, a page break and `cd` in NORMAL_TEXT had one empty line
    between the two rules. Vertical tabs after the last page break of a paragraph holding text end
    the rule's line themselves: `ab`, a page break and a vertical tab were `ab` and the rule on two
    lines, and no third."""
    out = ""
    pieces = text.split(PAGE_BREAK)
    for i, piece in enumerate(pieces):
        if i:
            final = i == len(pieces) - 1
            tabs = pieces[i - 1] and not pieces[i - 1].strip("\x0b")
            start = out and not (tabs and (heading or "".join(pieces[:i]).strip("\x0b")))
            closed = final and not piece.strip("\x0b") and bare.strip("\x0b")
            end = (piece or (final and not bare)) and not closed
            out += ("\x0b" if start else "") + _RULE + ("\x0b" if end else "")
        out += piece
    return out


def _plain_lines(content: list[dict], note, items: _Items) -> list[str]:
    """Stored content as `files.export` writes it as `text/plain`, a line per paragraph. A vertical
    tab is a CRLF and drops the separator after it (`_after_break`), a tab is eight spaces, a page
    break is `_page_breaks`' and a footnote reference ``note``'s. A paragraph holding no text but
    vertical tabs or page breaks, or nothing, takes one CRLF more, and one other than a HEADING_n
    takes the CRLFs `_lead_breaks` counts; a HEADING_n holding nothing is left out, and one holding
    no text but vertical tabs or page breaks that ends with a CRLF is one fewer (measured
    2026-11-03: a page break alone in HEADING_1 to HEADING_6 was the rule alone, and a page break
    then a vertical tab in a HEADING_2 the rule and one CRLF). Real's bytes and these agree on every
    paragraph of up to three of text, a vertical tab, a vertical-tab link, a page break and a
    footnote reference, and of four without the link, in NORMAL_TEXT, HEADING_2 and TITLE, each
    between two paragraphs of text, measured 2026-11-03. A list paragraph opens with its marker
    (`_Items`), and one holding nothing is its marker alone, with no CRLF after it (an empty
    checkbox item then `bold item` were `* * bold item`). A table's cells are written in order, a
    tab opening the line after each cell's last: measured 2026-11-03 on tables of empty cells,
    cells of two paragraphs, a table in a cell and two tables apart by an empty paragraph."""
    lines = []
    held = ""
    tab = ""  # the tabs the next line opens with
    for paragraph in _flow(content):
        if paragraph is None:
            tab += "\t"
            continue
        text = "".join(_after_break(t) for t, _ in _paragraph_runs(paragraph, note))
        if "bullet" in paragraph:
            level, number, glyphs = items.item(paragraph["bullet"])
            marker = held + "   " * level + (f"{number}. " if _numbered(glyphs) else "* ")
            if not text:
                held = marker
                continue
            text, held = marker + text, ""
        elif held:
            text, held = held + text, ""
        bare = text.replace(PAGE_BREAK, "")
        heading = _named(paragraph).startswith("HEADING_")
        if not heading:
            text = _with_lead_breaks(text, _lead_breaks(paragraph))
        if PAGE_BREAK in text:
            text = _page_breaks(text, bare, heading)
        if heading:
            if not text:
                continue
            if not bare.strip("\x0b"):
                text = text.removesuffix("\x0b")
        else:
            if not bare.strip("\x0b"):
                text += "\x0b"
        lines.append(tab + "".join(map(_plain_char, text)))
        tab = ""
    return lines + ([held] if held else [])


def _flow(content: list[dict]) -> Iterator[dict | None]:
    """Each paragraph of stored content in order, a table's cells' where the table stands, and None
    where each cell ends, a cell a merged cell covers left out (measured 2026-11-09: `c1`, `c2` of
    a merged first row, then a tab and `c3`)."""
    for el in content:
        if "paragraph" in el:
            yield el["paragraph"]
        elif "table" in el:
            covered = _covered(el["table"])
            for r, row in enumerate(el["table"]["tableRows"]):
                for c, cell in enumerate(row["tableCells"]):
                    if (r, c) in covered:
                        continue
                    yield from _flow(cell["content"])
                    yield None


def _covered(table: dict) -> set[tuple[int, int]]:
    """The cells of a stored table that a merged cell covers, by row and column."""
    out = set()
    for r, row in enumerate(table["tableRows"]):
        for c, cell in enumerate(row["tableCells"]):
            style = cell["tableCellStyle"]
            out |= {
                (r + dr, c + dc)
                for dr in range(style.get("rowSpan", 1))
                for dc in range(style.get("columnSpan", 1))
                if dr or dc
            }
    return out


class _Items:
    """The level, number and glyphs of each list paragraph an export reaches, in order. Measured
    2026-11-03: a numbered list counts 1, 2, 3 at each level whatever its glyphs (an UPPER_ROMAN
    list was `1.`, an ALPHA level `1.` and `2.`), a level counting anew under each item above it,
    and a list made after a paragraph of no list starts at 1."""

    def __init__(self, lists: dict):
        self.lists = lists
        self.counts: dict[str, list[int]] = {}
        # per list, the Markdown items a later one may nest under: level, marker, children so far
        self.markers: dict[str, list[tuple[int, str, list[int]]]] = {}

    def item(self, bullet: dict) -> tuple[int, int, dict]:
        list_id = bullet["listId"]
        level = bullet.get("nestingLevel", 0)
        counts = self.counts.setdefault(list_id, [0] * 9)
        counts[level] += 1
        counts[level + 1 :] = [0] * (8 - level)
        return level, counts[level], self.lists[list_id]["listProperties"]["nestingLevels"][level]


def _numbered(glyphs: dict) -> bool:
    return glyphs.get("glyphType") not in (None, "GLYPH_TYPE_UNSPECIFIED", "NONE")


def _export_parts(doc: dict) -> tuple[list[dict], list[dict], list[dict], dict, list, dict]:
    """What an export renders of a document: every tab's body one after another, depth first, the
    first tab's header and footer, and the footnotes numbered across the tabs by their references,
    each footnote's id with its content. Measured 2026-11-02: a second tab's body followed the
    first's with no title, its header and footer were left out, and its first footnote was `[2]`
    after the first tab's `[1]`."""
    tabs = [_with_named_text(tab) for tab, *_ in walk(doc["tabs"])]
    body = [el for tab in tabs for el in tab["body"]]
    lists = {lid: made for tab in tabs for lid, made in tab["lists"].items()}
    first = doc["tabs"][0]
    header = next(iter(first["headers"].values()), [])
    footer = next(iter(first["footers"].values()), [])
    notes = [
        (
            pe["footnoteReference"]["footnoteId"],
            tab["footnotes"][pe["footnoteReference"]["footnoteId"]],
        )
        for tab in tabs
        for paragraph in paragraphs_of(tab["body"])
        for pe in paragraph["elements"]
        if "footnoteReference" in pe
    ]
    numbers = {fid: n for n, (fid, _) in enumerate(notes, 1)}
    return body, header, footer, numbers, notes, lists


def _with_named_text(tab: dict) -> dict:
    """``tab``, and when a write changed its named styles a copy whose paragraphs each carry
    them (`_named_text`)."""
    if "namedStyles" not in tab:
        return tab
    styles = {s["namedStyleType"]: s["textStyle"] for s in tab["namedStyles"]["styles"]}
    tab = copy.deepcopy(tab)
    for content in (
        tab["body"],
        *tab["headers"].values(),
        *tab["footers"].values(),
        *tab["footnotes"].values(),
    ):
        for paragraph in paragraphs_of(content):
            paragraph[_NAMED_TEXT] = styles
    return tab


def plain_text(doc: dict) -> str:
    """A document as `files.export` serves it as `text/plain`: a byte-order mark, then the first
    tab's header, every tab's body, the first tab's footer, and when there are footnotes a
    `_RULE` and each footnote after its number in brackets, the number its reference is written
    as too (`_plain_lines`), all joined by CRLF and trimmed at both ends. Measured 2026-11-02; and
    on 2026-11-03 a footnote that was a list paragraph started its marker on the line after its
    number, and a character a style split was written whole."""
    body, header, footer, numbers, notes, lists = _export_parts(doc)
    items = _Items(lists)

    def note(fid: str) -> str:
        return f"[{numbers[fid]}]"

    lines = [
        *_plain_lines(header, note, items),
        *_plain_lines(body, note, items),
        *_plain_lines(footer, note, items),
    ]
    if notes:
        lines.append(_RULE)
        for n, (_, content) in enumerate(notes, 1):
            listed = any("bullet" in el.get("paragraph", {}) for el in content[:1])
            text = "\r\n".join(_plain_lines(content, note, items))
            lines.append(f"[{n}]" + ("\r\n" if listed else "") + text)
    return "\ufeff" + _served_text("\r\n".join(lines).strip(_TRIMMED))


# Markdown. A paragraph is a line, a vertical tab in it a hard break (two spaces and a newline),
# and each paragraph or table is joined to the one before it by a hard break or stands apart from
# it by a blank line. Two or more breaks with nothing but empty lines between them are one blank
# line.
_BREAK, _BLOCK, _AFTER_ITEM = object(), object(), object()

# Escaped wherever they stand. `+`, `-` and `=` are escaped at a word's start, after a space, a tab
# or the start of a run; a run of digits there is escaped at the `.` or `)` that ends it before a
# space; and the `:` of `http://`, `https://` or `ftp://` and the `.` of `www.`, in any case (U+017F
# `ſ` reading as `s`), where `_word_before` finds no word character before them in the run. A `&` is
# escaped before an ASCII letter. A run is a span of one text style (`_spans`).
_ALWAYS = set("!#$*<>[\\]_`|~")
_WORD_START = re.compile(r"(?<![^ \t])")
_LIST_NUMBER = re.compile(r"(?<![^ \t])[0-9]+([.)])(?=[ \t]|$)")
_AUTOLINK = re.compile(r"(?:https?|ftp)(:)//|www(\.)", re.IGNORECASE)

# A URL keeps every character but these: a space, a tab, LF and CR are `%` and their code in two
# columns (`%20`, `% 9`), and the rest are backslash-escaped.
_URL_ESCAPED = set("()<>\\`")

# The marks Markdown spells, by rank: a link 0, italic 1, bold 2, strikethrough 3. Marks opening at
# one character open in rank order, a link outermost.
_MARK_ORDER = ("link", "italic", "bold", "strikethrough")
_DELIMITER = {"italic": "*", "bold": "**", "strikethrough": "~~"}


def _escape(text: str, notes: Iterator[int]) -> list[str]:
    """Each character of one run as Markdown writes it, a footnote reference as `[^n]` with the
    next of ``notes``."""
    out = [f"[^{next(notes)}]" if c == FOOTNOTE else f"\\{c}" if c in _ALWAYS else c for c in text]
    for i, c in enumerate(text):
        if c in "+-=" and _WORD_START.match(text, i):
            out[i] = f"\\{c}"
        elif c == "&" and text[i + 1 : i + 2].isascii() and text[i + 1 : i + 2].isalpha():
            out[i] = "\\&"
    for m in _LIST_NUMBER.finditer(text):
        out[m.start(1)] = f"\\{text[m.start(1)]}"
    at = 0
    while m := _AUTOLINK.search(text, at):
        at = m.start() + 1
        if not _word_before(text, m.start()):
            g = m.start(1) if m.start(1) >= 0 else m.start(2)
            out[g] = f"\\{text[g]}"
            at = m.end()
    return out


def _word_before(text: str, at: int) -> bool:
    """Whether a word character stands before `text[at]` in a run, as `java.util.regex`'s `\\b`
    reads one: an ASCII letter, digit or `_`, or a nonspacing mark (Mn) after a letter or digit of
    any script with only nonspacing marks between. A character past U+FFFF ends that walk as no
    letter, since Java steps back one UTF-16 unit and reads the low surrogate. Real's answers on
    2026-11-01 match it with `0`, `A`, `e`, `w`, `é`, `α`, `_`, a space and `-` before each of
    U+00AD, U+0301, U+0345, U+034F, U+0903, U+1160, U+200C, U+200D, U+2060, U+20DD, U+3099, U+FE0F,
    U+FE20, U+1F3FB, U+E0100 and U+0301 U+0302."""
    if not at:
        return False
    c = text[at - 1]
    if c.isascii() and (c.isalnum() or c == "_"):
        return True
    if unicodedata.category(c) != "Mn":
        return False
    for c in reversed(text[:at]):
        if ord(c) > 0xFFFF:
            return False
        kind = unicodedata.category(c)
        if kind in ("Lu", "Ll", "Lt", "Lm", "Lo", "Nd"):
            return True
        if kind != "Mn":
            return False
    return False


def _url(url: str) -> str:
    return "".join(
        f"%{ord(c):2X}" if c in " \t\n\r" else f"\\{c}" if c in _URL_ESCAPED else c for c in url
    )


def _marks(style: dict) -> frozenset:
    out = {k for k in _DELIMITER if style.get(k)}
    if style.get("link", {}).get("url") is not None:
        out.add(("link", style["link"]["url"]))
    return frozenset(out)


def _rank(mark) -> int:
    return _MARK_ORDER.index(mark[0] if isinstance(mark, tuple) else mark)


def _delimiter(mark, closing: bool = False) -> str:
    if isinstance(mark, tuple):
        return f"]({_url(mark[1])})" if closing else "["
    return _DELIMITER[mark]


# Real's Markdown writer, read off its answers on 2026-10-31 and 2026-11-01 (Google documents none
# of it). Its delimiters do not nest: where marks end, the lowest-rank ending mark closes with every
# mark opened above it, in rounds; the marks that continue reopen in an order read off a copy of the
# stack, and a new mark of lower rank than a closing one takes a closer's place. An opener waits out
# spaces and tabs, and a closer that meets a waiting opener cancels it.


def _rounds(stack: list, marks: set) -> list:
    """The rounds that close `stack`'s ending marks, each (index, inner, target): the lowest-rank
    ending mark is the target, every mark above it the inner, and the next round runs below it."""
    rest, rounds = list(stack), []
    while ending := [m for m in rest if m not in marks]:
        target = min(ending, key=_rank)
        at = rest.index(target)
        rounds.append((at, rest[at + 1 :], target))
        rest = rest[:at]
    return rounds


def _transition(stack: list, marks: set, end: dict, now: int) -> tuple:
    """Where the marks open, `stack` (bottom first), give way to the next run's `marks`: the marks
    closed, the marks opened, the stack after, the rounds, and the (new mark, closer's mark) a
    substitution made. `end[m]` is the first later run without the mark m, `now` this run.

    A round prints the part not printed yet of one close list of its inner and the earlier rounds',
    sorted by (end, rank) with an ending mark's end `now`, then its target. The continuing marks
    reopen read off a copy of the stack from which the ending marks are swap-removed, highest rank
    first, each found from the copy's end; where link 1 gives way to link 2, link 2 enters the copy
    between the first two removals when the first is the stack's top and the second is not a link
    and not on top after it."""
    new = sorted((m for m in marks if m not in stack), key=_rank)
    rounds = _rounds(stack, marks)
    if not rounds:
        return [], new, stack + new, rounds, None
    base = stack[: rounds[-1][0]]
    ends = [m for m in stack if m not in marks]

    def key(m) -> tuple:
        return (end[m] if m in marks else now, _rank(m))

    sub = at_round = dropped = None
    for k, (_, inner, target) in enumerate(rounds):
        lower = [n for n in new if _rank(n) < _rank(target)]
        if lower and any(key(m) < key(max(lower, key=key)) for m in inner):
            sub, at_round = max(lower, key=key), k
            break
    closes, closed = [], []
    for k, (_, inner, target) in enumerate(rounds):
        printed = len(closes)
        closes = sorted(closes + inner, key=key)
        if k == at_round:
            dropped = next(m for m in closes if m in inner)
            closes = sorted([m for m in closes if m != dropped] + [sub], key=key)
        closed += closes[printed:] + [target]
    lead = [t for _, inner, t in itertools.takewhile(lambda r: not r[1], rounds)]
    copy, size = list(stack), len(stack)
    if dropped is not None:
        copy[stack.index(dropped)] = sub
    for m in lead:
        at = copy[:size].index(m)
        copy[at], size = copy[size - 1], size - 1
    removed = sorted((m for m in ends if m not in lead and m != dropped), key=lambda m: -_rank(m))
    link2 = [n for n in new if isinstance(n, tuple)]
    push = sub is None and link2 and any(isinstance(m, tuple) for m in ends) and len(removed) > 1
    push = push and removed[0] == stack[-1] and not isinstance(removed[1], tuple)
    for i, m in enumerate(removed):
        if push and i == 1 and copy[size - 1] != m:
            copy[size : size + 1], size = link2[:1], size + 1
        at = max(j for j, c in enumerate(copy) if c == m)
        copy[at], size = copy[size - 1], size - 1
    targets = {t for *_, t in rounds}
    slots = [i for i in range(rounds[-1][0] + 1, len(stack)) if stack[i] not in targets]
    top = max(map(_rank, ends))
    low = [n for n in new if _rank(n) < top]
    high = [n for n in new if _rank(n) >= top]
    if sub is not None:
        mid = []
        for j, m in enumerate(m for m in reversed(stack) if m in marks and m not in base):
            read = copy[slots[-1 - j]] if j < len(slots) else m
            mid.append(read if m != dropped else dropped if read == sub else sub)
        opened = low[::-1] + mid + high
    else:
        reads = [copy[slots[i]] for i in reversed(range(len(closes))) if closes[i] in marks]
        if any(m not in marks for m in reads):
            opened = reads + low[::-1] + high
        elif len(set(reads)) == len(reads):
            opened = low[::-1] + reads + high
        else:
            opened = reads[:1] + low[::-1] + reads[1:] + high
    after = base + [m for m in stack[len(base) :] if m in marks] + new
    return closed, opened, after, rounds, (sub, dropped) if sub is not None else None


def _commit_at(rounds, closed, held, before, after, swap) -> int | None:
    """The round before which a transition writes the pending spaces and tabs and the `held`
    openers ([mark, anchors] pairs), or None to keep holding them."""
    if not held:
        return None
    new, ended = after - before, before - after
    low = min(map(_rank, new), default=None)
    below = (
        None if low is None else next((k for k, r in enumerate(rounds) if low < _rank(r[2])), None)
    )
    took = min(len(closed), len(held))
    if any(anchors for _, anchors in held[len(held) - took :]):
        return 0
    if new and (not ended or low < min(map(_rank, ended))):
        return below
    marks = [m for m, _ in held]
    if any(m in marks for m in rounds[-1][1]):
        return 0 if any(r[1] for r in rounds[:-1]) else below
    if took < len(closed):
        end = 0
        for k, (_, inner, _) in enumerate(rounds):
            end += len(inner) + 1
            if took < end:
                break
        if k <= 1:
            pairs = list(zip(closed, reversed(marks)))[:took]
            mixed = pairs[0][0] == pairs[0][1] and any(c != m for c, m in pairs[1:])
            if mixed and isinstance(rounds[0][2], tuple):
                return below
            return 0 if swap is not None and swap[0] in marks[len(marks) - took :] else None
        if not rounds[0][1]:
            return 0 if new and low <= _rank("italic") else None
    return 0 if rounds[0][1] else below


def _stretch(pieces: list[tuple[frozenset, str, list[str]]]) -> str:
    """One stretch of a paragraph (the runs between two vertical tabs) as Markdown, from its
    (marks, text, escaped text) pieces. At each change of marks a closer takes the last held opener,
    else the opener written last, else is written, and before the round `_commit_at` picks the
    pending spaces and tabs and the held openers are written; the new openers are then held. A held
    opener's anchors count the changes it stayed held across that opened marks or took two or more
    openers."""
    sets = [m for i, (m, *_) in enumerate(pieces) if m != (pieces[i - 1][0] if i else frozenset())]
    sets.append(frozenset())
    out: list[tuple[str, bool]] = []
    held: list[list] = []
    pending, stack = "", []

    def commit() -> None:
        nonlocal pending
        out.extend([(pending, False)] if pending else [])
        out.extend((_delimiter(m), True) for m, _ in held)
        pending = ""
        held.clear()

    def transition(now: int, before: frozenset) -> None:
        nonlocal stack
        after = sets[now]
        end = {m: next(j for j in range(now, len(sets)) if m not in sets[j]) for m in after}
        closed, opened, stack_after, rounds, swap = _transition(stack, set(after), end, now)
        at = _commit_at(rounds, closed, held, before, after, swap)
        took = start = 0
        for k, (_, inner, _) in enumerate(rounds):
            if k == at:
                commit()
            for m in closed[start : start + len(inner) + 1]:
                if held or (out and out[-1][1]):
                    (held or out).pop()
                    took += 1
                else:
                    out.append((_delimiter(m, closing=True), False))
            start += len(inner) + 1
        for h in held:
            h[1] += bool(opened) or took >= 2
        held.extend([m, 0] for m in opened)
        stack = stack_after

    step, now = -1, frozenset()
    for marks, text, escaped in pieces:
        if marks != now:
            step += 1
            transition(step, now)
            now = marks
        core = [i for i, c in enumerate(text) if c not in " \t"]
        if not core:
            pending += "".join(escaped)
            continue
        pending += "".join(escaped[: core[0]])
        commit()
        out.append(("".join(escaped[core[0] : core[-1] + 1]), False))
        pending = "".join(escaped[core[-1] + 1 :])
    transition(step + 1, now)
    commit()
    return "".join(text for text, _ in out)


def _inline(runs: list[tuple[str, dict]], named: dict, notes: Iterator[int], heading=False) -> list:
    """A paragraph's runs as Markdown: text and a `_BREAK` for each vertical tab, or in a heading a
    space. A vertical tab closes every mark; each stretch between two is `_stretch`, where runs
    whose marks are equal, as for text styles that part on underline alone, meet without a
    transition, each escaped as a run of its own. On 2026-11-01 real wrote such runs so, among them
    three italic, strikethrough runs (two spaces, a space and a tab, a tab and `a`) with the outer
    two underlined, as their spaces and tabs and then `*~~a~~*`."""
    stretches: list[list] = [[]]
    for text, style in runs:
        marks = _marks({**named, **style})
        for piece in re.split("(\x0b)", text):
            if piece == "\x0b":
                stretches.append([])
            elif piece:
                stretches[-1].append((marks, piece, _escape(piece, notes)))
    out: list = []
    line = ""
    for n, stretch in enumerate(stretches):
        line += _stretch(stretch)
        if n < len(stretches) - 1:
            if heading:
                line += " "
                continue
            out += [line, _BREAK]
            line = ""
    return [*out, line]


def markdown(doc: dict) -> str:
    """A document as `files.export` serves it as `text/markdown` or `text/x-markdown`: every tab's
    body one after another (`_export_parts`), and then each footnote as `[^n]: ` and its content,
    the lines after its first indented four spaces, each two apart by a blank line. Measured
    2026-11-02: a page break wrote nothing, a reference `[^n]` inside the marks around it, and no
    header or footer was written; measured 2026-11-03, a body ending in a blank line, after two
    or more empty paragraphs, took no second one before the first footnote."""
    body, _, _, _, notes, lists = _export_parts(doc)
    refs = iter(range(1, len(notes) + 1))
    items = _Items(lists)
    anchors = _anchors(body, [content for _, content in notes])
    out = _markdown(body, refs, items, anchors)
    for n, (_, content) in enumerate(notes, 1):
        lines = _markdown(content, refs, items, anchors).split("\n")
        out = (
            (out.removesuffix("\n\n") if n == 1 else out)
            + f"\n\n[^{n}]: "
            + "\n".join([lines[0]] + [f"    {x}" if x else x for x in lines[1:]])
        )
    return out


def _anchors(body: list[dict], notes: list[list[dict]]) -> dict[str, str]:
    """The anchor of each heading a link of the Doc goes to, by its `headingId`: its text trimmed
    and lower-cased, each run of white space a `-`, and `-1`, `-2` after each anchor one before it
    has. Measured 2026-11-03: `Punct! ?., end` was `punct!-?.,-end`, `Ünïcode Ä` `ünïcode-ä`, a
    second `Same` `same-1`, and a heading no link goes to took none."""
    linked = {
        pe["textRun"]["textStyle"]["link"]["heading"]["id"]
        for content in (body, *notes)
        for paragraph in paragraphs_of(content)
        for pe in paragraph["elements"]
        if "heading" in pe.get("textRun", {}).get("textStyle", {}).get("link", {})
    }
    out: dict[str, str] = {}
    taken: dict[str, int] = {}
    for paragraph in paragraphs_of(body):
        hid = paragraph.get("paragraphStyle", {}).get("headingId")
        if hid not in linked:
            continue
        text = "".join(t for t, _ in _paragraph_runs(paragraph))
        slug = re.sub(r"\s+", "-", text.strip().lower())
        n = taken.get(slug, 0)
        taken[slug] = n + 1
        out[hid] = f"{slug}-{n}" if n else slug
    return out


def _anchored(style: dict, anchors: dict[str, str]) -> dict:
    """A run's style with a link to a heading as a link to its anchor, and one to a tab as a
    link to nothing: measured 2026-11-03, `[cd](#head)` and `[cd]()`."""
    link = style.get("link", {})
    if "heading" in link:
        return style | {"link": {"url": "#" + anchors.get(link["heading"]["id"], "")}}
    if "tabId" in link:
        return style | {"link": {"url": ""}}
    return style


class _Nesting:
    """Where a Markdown export writes each paragraph in no list, and what joins each block to the
    one before. Measured 2026-11-09 on paragraphs indented up to 150 points, after no item and
    after numbered, bulleted and checkbox items nested up to three levels deep:

    - A paragraph indented `s` points (`indentStart`) goes under the first `s // 36` items the
      last list holds open (`_Items.markers`), or all of them when fewer, its first line
      indented by their markers as `_list_marker` indents an item under them. It goes under none
      once a paragraph with text went under none since the last item, or an empty one right after
      a section break. An empty paragraph under none did not stop the next one going under the
      items, and on 2026-11-10 neither did an empty quote, `> `, or an empty heading, `## `; an
      empty one right after a section break did.
    - It is a quote, a `> ` for each 30 points it stands past the items it goes under, when that
      is a whole multiple of 30: under no item 30 points were `> ` and 60 `> > `, where 29, 31, 65
      and 66 were nothing; under one item 66 points were `> `.
    - A line with text after a vertical tab in it starts with its `> `s and, when it is under
      items, the width of every item open, those it is not under among them. An empty line there
      was written as nothing on 2026-11-10, its hard breaks either side one blank line.
    """

    def __init__(self, items: _Items):
        self.items = items
        self.list_id: str | None = None  # the list of the last item
        self.closed = False  # whether paragraphs go under no item until the next item
        # whether the first block after the last item joined it, with no table or section break
        # since
        self.tight: bool | None = None
        self.before = ("", 0)  # the kind and step of the block before

    def open(self) -> list[tuple[int, str, list[int]]]:
        """The items the last list holds open, outermost first."""
        return self.items.markers[self.list_id][1:] if self.list_id else []

    def place(self, paragraph: dict) -> tuple[str, int, str, str]:
        """A paragraph in no list: `under` items, or under none `alone` with text or `empty`;
        its step, `s // 36`; and what its first line and each line with text after a vertical tab
        start with."""
        start = paragraph["paragraphStyle"].get("indentStart", {}).get("magnitude") or 0
        step = int(start // 36)
        under = [] if self.closed else self.open()[:step]
        past = start - 36 * len(under)
        quote = "> " * int(past // 30) if past % 30 == 0 else ""
        if under:
            return "under", step, " " * _width(under) + quote, quote + " " * _width(self.open())
        return "alone" if _spans(paragraph) else "empty", step, quote, quote

    def joins(self, kind: str, step: int, apart: bool, broken: bool) -> bool:
        """Whether a block of ``kind`` at ``step`` joins the block before by a hard break, rather
        than standing apart by a blank line; ``apart`` when a heading or a table is either side,
        ``broken`` when a section break stands between them. A section break after an item or a
        paragraph under items sets the block after it apart: measured 2026-11-09, items of one
        list or of two either side of a break were a blank line apart, and plain paragraphs either
        side of one a hard break; on 2026-11-10 a paragraph under an item and the paragraph or item
        after a break were too. A paragraph under items joins the item before it when one step (36
        points) past the item's level, and a paragraph before it under the same items at its own
        step when `tight`; a list item joins an item before it, and a paragraph under items before
        it when `tight`; and a paragraph under no item joins the block before unless that is an
        item or under items."""
        before, before_step = self.before
        if apart or broken and before in ("item", "under"):
            return False
        if kind == "under":
            if before == "item":
                return step == self.open()[-1][0] + 1
            return before == "under" and before_step == step and bool(self.tight)
        if kind == "item":
            return before == "item" or (before == "under" and bool(self.tight))
        return before not in ("item", "under")

    def went(self, kind: str, step: int, joined: bool, paragraph: dict, broken: bool) -> None:
        """Take a block once placed, whether it ``joined`` the block before, and whether a
        section break stands before it (``broken``). Measured 2026-11-10: after a table or a
        section break among paragraphs under an item, two paragraphs under it at one step were a
        blank line apart, and after a table a paragraph under it and the next item too, where with
        a heading in the table's place two such paragraphs were joined."""
        if kind == "item":
            list_id = paragraph["bullet"]["listId"]
            # Drive files.export (2026-12-29): the first item of another list nests
            # under the preceding markers too. It has its own numbering.
            if list_id not in self.items.markers and not self.closed and self.open():
                self.items.markers[list_id] = [(-1, "", [0])] + [
                    (level, marker, [0]) for level, marker, _ in self.open()
                ]
            self.list_id, self.closed, self.tight = list_id, False, None
        else:
            # A paragraph in no list ends its list's open items and their numbering: the list's next
            # item is at no indent, numbered by its place at its own level.
            if kind == "alone" and self.list_id:
                self.items.markers.pop(self.list_id, None)
            self.closed = self.closed or kind == "alone" or kind == "empty" and broken
            if kind == "table" or broken:
                self.tight = False
            elif self.tight is None:
                self.tight = joined
        self.before = (kind, step)


def _width(markers: list[tuple[int, str, list[int]]]) -> int:
    """The indent of a line under ``markers``: each one's first word and a space."""
    return sum(len(marker.split(" ")[0]) + 1 for _, marker, _ in markers)


def _markdown(
    content: list[dict], notes: Iterator[int], items: _Items, anchors: dict[str, str]
) -> str:
    """Stored content as Markdown: TITLE as `#`, SUBTITLE as `##` and HEADING_n as n `#`s, a
    heading's vertical tab a space; bold, italic, strikethrough and links in a paragraph's named
    style or its runs' as `**`, `*`, `~~` and `[text](url)`, underline as nothing; a list paragraph
    after its marker (`_list_marker`), each line with text after a vertical tab in it after the
    width of every item open, its own among them (`_width`); a paragraph in no list where `_Nesting`
    puts it, each block joined to the one before or apart from it as `_Nesting.joins` says, and a
    table as `_table` writes it. Measured 2026-11-15, a line after a vertical tab in a list item:
    `1. aa` and `- [ ] aa` were followed by `   z` and `  z`, `10. aa` by `    z`, and `   1. bb`,
    under `1. aa`, by `      z`. A line of exactly two spaces, its prefix included, after another
    line and with a blank line rather than a hard break first after it, is written as nothing, and
    the breaks either side of it as three newlines, the line after it then written as it is: real
    wrote a paragraph of two spaces so before a heading on 2026-11-01 and before a table, a list
    item and a paragraph on 2026-11-09, and on 2026-11-10 a vertical tab's line of two spaces before
    a heading, and of four paragraphs of two spaces each a blank line from the next, the first and
    the third. Real kept a first line of two spaces, and one with a hard break first after it, on
    2026-11-10. Nothing is trimmed, and nothing ends the last line."""
    at = [k for k, el in enumerate(content) if "paragraph" in el or "table" in el]
    blocks = [content[k].get("paragraph", content[k]) for k in at]
    levels = ["table" if "table" in b else _MARKDOWN_LEVEL.get(_named(b)) for b in blocks]
    listed = ["bullet" in b for b in blocks]
    tokens: list = []
    nesting = _Nesting(items)
    for i, (paragraph, level) in enumerate(zip(blocks, levels)):
        prefix = rest = ""
        if level == "table":
            kind, step = "table", 0
        elif listed[i]:
            kind, step = "item", 0
        else:
            kind, step, prefix, rest = nesting.place(paragraph)
        joined = broken = False
        if i:
            broken = any("sectionBreak" in el for el in content[at[i - 1] + 1 : at[i]])
            joined = nesting.joins(kind, step, bool(level or levels[i - 1]), broken)
            separator = _AFTER_ITEM if listed[i - 1] and kind == "empty" else _BLOCK
            tokens.append(_BREAK if joined else separator)
        nesting.went(kind, step, joined, paragraph, broken)
        if level == "table":
            tokens.append(_table(paragraph["table"], notes, anchors))
            continue
        runs = [(text, _anchored(style, anchors)) for text, style in _spans(paragraph)]
        named = _named_text(paragraph)
        if listed[i]:
            prefix = _list_marker(items, paragraph["bullet"])
            rest = " " * _width(nesting.open())
        if level:
            heading = "".join(_inline(runs, named, notes, heading=True))
            anchor = anchors.get(paragraph["paragraphStyle"].get("headingId"))
            tokens.append(
                prefix + "#" * level + " " + heading + (f" {{#{anchor}}}" if anchor else "")
            )
            continue
        tokens += [
            (rest if n else prefix) + x if isinstance(x, str) and (x or not n) else x
            for n, x in enumerate(_inline(runs, named, notes))
        ]
    lines, pending = [], []  # each line with the breaks before it
    for t in tokens:
        if t is _BREAK or t is _BLOCK or t is _AFTER_ITEM:
            pending.append(t)
        elif t:
            lines.append((pending, t))
            pending = []
    lines.append((pending, ""))
    out, k = "", 0
    while k < len(lines):
        before, line = lines[k]
        after = lines[k + 1][0] if k + 1 < len(lines) else []
        # Drive files.export (2026-12-29): before one empty paragraph between
        # two block breaks, the last two spaces of an item become a newline.
        if line.endswith("  ") and after == [_AFTER_ITEM, _BLOCK]:
            out += _separator(before) + line[:-2] + "\n"
            k += 1
        elif line == "  " and before and after[:1] == [_BLOCK]:
            out += "\n\n\n" + lines[k + 1][1]
            k += 2
        else:
            out += _separator(before) + line
            k += 1
    return out


def _table(table: dict, notes: Iterator[int], anchors: dict[str, str]) -> str:
    """A table as Markdown: a row of `|`s per row, its first row the header, and
    each cell its paragraphs' runs, a table's in it among them, one after another
    with a space between, as no list marker, heading or line break, the first row's bold left out.
    Measured 2026-11-03: a cell of `Head` as HEADING_1 and `body` was `Head body`, a list item
    `item1 item2`, a vertical tab and a tab were written as themselves, a cell's trailing spaces
    kept and an empty cell `|  |`; a bold run and a bold link in the first row were plain, in the
    second `**` and `[**…**]`, and italic and struck-through text in the first row was marked.
    Measured 2026-11-05: an empty paragraph of a table inside a cell was left out, where the
    cell's own empty paragraph was kept. Measured 2026-11-09: a cell a merged cell covers was
    written empty, and a column every cell of which a merged cell covers was aligned `-----`.
    Measured 2026-11-10: a column was aligned `:----` where every paragraph of its cells was START
    or JUSTIFIED, `:---:` where every one was CENTER, `----:` where every one was END and `-----`
    where any two differed, an empty paragraph counting, a merged cell's in its first column and a
    covered cell's in none. Measured 2026-11-11: each paragraph of a table inside a cell counted in
    that cell's column, an empty one among them."""
    covered = _covered(table)
    markers = {"CENTER": ":---:", "END": "----:"}
    column_markers: list[set[str]] = [set() for _ in table["tableStyle"]["tableColumnProperties"]]
    rows = []
    for n, row in enumerate(table["tableRows"]):
        cells = []
        for c, cell in enumerate(row["tableCells"]):
            lines = []
            for el in cell["content"]:
                own = "paragraph" in el
                for paragraph in [el["paragraph"]] if own else paragraphs_of([el]):
                    if (n, c) not in covered:
                        alignment = paragraph.get("paragraphStyle", {}).get("alignment")
                        column_markers[c].add(markers.get(alignment, ":----"))
                    named = _named_text(paragraph)
                    pieces = []
                    for text, style in _spans(paragraph):
                        marks = _marks({**named, **_anchored(style, anchors)})
                        marks = marks - {"bold"} if n == 0 else marks
                        pieces.append((marks, text, _escape(text, notes)))
                    line = _stretch(pieces)
                    if own or line:
                        lines.append(line)
            cells.append(" ".join(lines))
        rows.append("| " + " | ".join(cells) + " |")
    aligned = [next(iter(values)) if len(values) == 1 else "-----" for values in column_markers]
    return "\n".join([rows[0], "| " + " | ".join(aligned) + " |", *rows[1:]])


# The arrow and left-triangle glyphs `_list_marker` writes as `-`.
_DASHED = frozenset("\u2794\u27a2\u25c4")


def _list_marker(items: _Items, bullet: dict) -> str:
    """A list paragraph's marker in Markdown and the space after it, indented by the width of the
    first word of each level's marker above it, and a space. Measured 2026-11-03 on every preset: a
    numbered level is its number and `.`, or `)` where its glyph format ends with one, an arrow or a
    left triangle `-`, a checkbox `- [ ]` and any other glyph `*`; a level under `*` or `- [ ]` was
    indented two spaces, and under `1.` three. Measured 2026-11-05 and 2026-11-10 on items under a
    level no item above them holds: an item is one step deeper than the item above it at the most,
    indented by the markers it is under alone (levels 0, 3, 1, 2, 3 as `1.`, `   1.`, `   2.`,
    `      1.`, `         1.`, and 0, 2, 2 as `*`, `  *`, `    *`), and its number is its place
    among the items under the same one or its place at its own level, whichever is greater (levels
    1, 1, 0 as `1.`, `   2.`, `2.`)."""
    level, ordinal, glyphs = items.item(bullet)
    # Drive files.export (2026-12-29): Markdown counts one implicit item at
    # each skipped level. Plain text counts only the items actually present.
    counts = items.counts[bullet["listId"]]
    for parent in range(level):
        counts[parent] = max(1, counts[parent])
    above = items.markers.setdefault(bullet["listId"], [(-1, "", [0])])
    while len(above) - 1 > level:
        above.pop()
    counted = above[-1][2]
    counted[0] += 1
    if _numbered(glyphs):
        number = max(counted[0], ordinal)
        marker = f"{number}{')' if glyphs['glyphFormat'].endswith(')') else '.'}"
    elif "glyphSymbol" not in glyphs:
        marker = "- [ ]"
    else:
        marker = "-" if glyphs["glyphSymbol"] in _DASHED else "*"
    indent = _width(above[1:])
    above.append((level, marker, [0]))
    return " " * indent + marker + " "


def _separator(breaks: list) -> str:
    """What the breaks between two lines, with only empty lines between them, are written as."""
    if not breaks:
        return ""
    return "  \n" if breaks == [_BREAK] else "\n\n"

"""Excel workbooks (.xlsx), written and read with the standard library (and defusedxml).

Two kinds. **Hand sheets:** a coder gets one .xlsx file with locked text cells and an answer
column that offers its choices in a dropdown, in Excel, Google Sheets or Numbers. **Data
workbooks** (the release's easy-access files): ``write_data_workbook`` writes sheets of plain
rows as they come, within Excel's limits, and ``read_data_rows`` reads one back as a stream.
``write_workbook`` writes a hand sheet:

- one visible sheet of text cells, each with a ``Style``: bold, a fill colour, wrapped, aligned,
  and locked or open for typing;
- column widths and a frozen first row;
- sheet protection without a password, so locked cells can't be changed by mistake;
- dropdowns (list validation) whose choices sit on a hidden sheet.

``read_workbook`` reads back the text of every cell of every sheet as Excel, Google Sheets,
Numbers or LibreOffice save it: shared or inline strings, rich text, numbers, booleans and the
cached values of formulas. It refuses a file that is not a workbook, a part that declares a
document type (DTD) and a part that is too large. Only zipfile and ElementTree are used.
"""

from __future__ import annotations

import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape, quoteattr

from defusedxml import DefusedXmlException
from defusedxml import ElementTree as SafeTree

MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_CONTENT = "application/vnd.openxmlformats-officedocument.spreadsheetml"
#: The hidden sheet that holds the dropdowns' choices.
CHOICES_SHEET = "Answer choices"
#: The largest part read, uncompressed (a hand sheet is a few MB at most).
MAX_PART = 50 * 1024 * 1024
#: Excel's limits: a sheet name, and the message of a dropdown that refuses a value.
MAX_SHEET_NAME, MAX_ERROR = 31, 225
_FIXED_TIME = (1980, 1, 1, 0, 0, 0)  # the same bytes for the same sheet
_ESCAPED = re.compile(r"_x([0-9A-Fa-f]{4})_")
_LOOKS_ESCAPED = re.compile(r"_(x[0-9A-Fa-f]{4}_)")
_NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_DIRECTIONS = {"context": None, "ltr": "1", "rtl": "2"}


class WorkbookError(ValueError):
    """The file is not a workbook that can be read."""


# ------------------------------------------------------------------ writing


@dataclass(frozen=True)
class Style:
    """How a cell looks, and whether a coder can type in it."""

    bold: bool = False
    fill: str | None = None  # an RGB colour, such as "EDEDED"
    wrap: bool = True
    align: str | None = None  # "left", "right" or "center"; None for the program's default
    direction: str = "context"  # "rtl", "ltr", or "context" (from the text's first letter)
    locked: bool = True  # a locked cell can't be changed while the sheet is protected


@dataclass(frozen=True)
class Dropdown:
    """A list of choices for the cells of one column, from ``first_row`` to ``last_row`` (row
    numbers as the spreadsheet shows them, from 1). Anything else typed there is refused, with
    ``error`` as the message."""

    column: int  # from 0 for column A
    first_row: int
    last_row: int
    choices: tuple[str, ...]
    error: str = ""


@dataclass
class Sheet:
    """The one visible sheet of a workbook: rows of (text, style) cells from cell A1."""

    name: str
    rows: list[list[tuple[str, Style]]]
    widths: tuple[float, ...] = ()
    freeze_first_row: bool = True
    protect: bool = True
    dropdowns: tuple[Dropdown, ...] = ()
    #: The cell selected when the file opens, such as "M2"; None for A1.
    active_cell: str | None = None


def column_name(index: int) -> str:
    """The letters of a column: 0 is A, 25 is Z, 26 is AA."""
    letters = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        letters = chr(ord("A") + rest) + letters
    return letters


def _encode(text: str) -> str:
    """Text as a workbook stores it: one kind of line break, and the characters XML can't hold
    written as _xHHHH_ (with a literal _xHHHH_ protected the same way)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _LOOKS_ESCAPED.sub(r"_x005F_\1", text)
    return _NOT_XML.sub(lambda m: f"_x{ord(m.group()):04X}_", text)


def _check_name(name: str) -> None:
    if not name or len(name) > MAX_SHEET_NAME or re.search(r"[\[\]:*?/\\]", name):
        raise ValueError(f"{name!r} can't name a sheet (1 to 31 characters, none of []:*?/\\).")
    if name.startswith("'") or name.endswith("'") or name.casefold() == "history":
        raise ValueError(f"{name!r} can't name a sheet.")


def _cell(ref: str, style: int, string: int | None) -> str:
    if string is None:
        return f'<c r="{ref}" s="{style}"/>'
    return f'<c r="{ref}" s="{style}" t="s"><v>{string}</v></c>'


def _xf(style: Style, fill: int) -> str:
    alignment = [f'horizontal="{style.align}"'] if style.align else []
    alignment.append('vertical="top"')
    if style.wrap:
        alignment.append('wrapText="1"')
    order = _DIRECTIONS[style.direction]
    if order:
        alignment.append(f'readingOrder="{order}"')
    return (
        f'<xf numFmtId="49" fontId="{int(style.bold)}" fillId="{fill}" borderId="0" xfId="0" '
        'applyNumberFormat="1" applyFont="1" applyFill="1" applyAlignment="1" '
        f'applyProtection="1"><alignment {" ".join(alignment)}/>'
        f'<protection locked="{int(style.locked)}"/></xf>'
    )


@dataclass
class _Parts:
    strings: dict[str, int] = field(default_factory=dict)
    styles: dict[Style, int] = field(default_factory=dict)

    def string(self, text: str) -> int | None:
        if not text:
            return None
        return self.strings.setdefault(_encode(text), len(self.strings))

    def style(self, style: Style) -> int:
        return self.styles.setdefault(style, len(self.styles) + 1)  # 0 is the default style


def _styles_xml(styles: dict[Style, int]) -> str:
    fills = list(dict.fromkeys(style.fill for style in styles if style.fill))
    fill_ids = {colour: n + 2 for n, colour in enumerate(fills)}  # 0 and 1 are reserved
    fill_xml = "".join(
        f'<fill><patternFill patternType="solid"><fgColor rgb="FF{colour}"/>'
        '<bgColor indexed="64"/></patternFill></fill>'
        for colour in fills
    )
    font = '<sz val="11"/><name val="Arial"/><family val="2"/>'
    xfs = "".join(_xf(style, fill_ids.get(style.fill, 0)) for style in styles)
    return (
        f'<styleSheet xmlns="{MAIN}">'
        f'<fonts count="2"><font>{font}</font><font><b/>{font}</font></fonts>'
        f'<fills count="{2 + len(fills)}"><fill><patternFill patternType="none"/></fill>'
        f'<fill><patternFill patternType="gray125"/></fill>{fill_xml}</fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>'
        f'</cellStyleXfs><cellXfs count="{1 + len(styles)}">'
        f'<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>{xfs}</cellXfs>'
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        "</styleSheet>"
    )


_MARGINS = (
    '<pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3" footer="0.3"/>'
)


def _sheet_xml(sheet: Sheet, parts: _Parts, choices_at: list[str]) -> str:
    rows = []
    width = max((len(row) for row in sheet.rows), default=1)
    for number, row in enumerate(sheet.rows, start=1):
        cells = "".join(
            _cell(f"{column_name(n)}{number}", parts.style(style), parts.string(text))
            for n, (text, style) in enumerate(row)
        )
        rows.append(f'<row r="{number}">{cells}</row>')
    last = f"{column_name(width - 1)}{max(len(sheet.rows), 1)}"
    view = '<sheetView tabSelected="1" workbookViewId="0">'
    active = sheet.active_cell or ("A2" if sheet.freeze_first_row else "A1")
    if sheet.freeze_first_row:
        view += '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        view += f'<selection pane="bottomLeft" activeCell="{active}" sqref="{active}"/>'
    else:
        view += f'<selection activeCell="{active}" sqref="{active}"/>'
    cols = "".join(
        f'<col min="{n}" max="{n}" width="{w:g}" customWidth="1"/>'
        for n, w in enumerate(sheet.widths, start=1)
    )
    protection = (
        '<sheetProtection sheet="1" objects="1" scenarios="1" formatColumns="0" formatRows="0"/>'
        if sheet.protect
        else ""
    )
    checks = ""
    if sheet.dropdowns:
        items = []
        for dropdown, source in zip(sheet.dropdowns, choices_at, strict=True):
            column = column_name(dropdown.column)
            cells = f"{column}{dropdown.first_row}:{column}{dropdown.last_row}"
            if len(dropdown.error) > MAX_ERROR:
                raise ValueError(f"a dropdown's message is longer than {MAX_ERROR} characters.")
            error = f" error={quoteattr(_encode(dropdown.error))}" if dropdown.error else ""
            items.append(
                '<dataValidation type="list" errorStyle="stop" allowBlank="1" '
                f'showErrorMessage="1"{error} sqref="{cells}"><formula1>{escape(source)}'
                "</formula1></dataValidation>"
            )
        checks = f'<dataValidations count="{len(items)}">{"".join(items)}</dataValidations>'
    return (
        f'<worksheet xmlns="{MAIN}" xmlns:r="{_REL}"><dimension ref="A1:{last}"/>'
        f'<sheetViews>{view}</sheetView></sheetViews><sheetFormatPr defaultRowHeight="15"/>'
        f"{f'<cols>{cols}</cols>' if cols else ''}<sheetData>{''.join(rows)}</sheetData>"
        f"{protection}{checks}{_MARGINS}</worksheet>"
    )


def _choices_xml(choices: list[str], parts: _Parts) -> str:
    rows = "".join(
        f'<row r="{n}"><c r="A{n}" t="s"><v>{parts.string(text)}</v></c></row>'
        for n, text in enumerate(choices, start=1)
    )
    return (
        f'<worksheet xmlns="{MAIN}" xmlns:r="{_REL}"><dimension ref="A1:A{len(choices)}"/>'
        f'<sheetData>{rows}</sheetData><sheetProtection sheet="1" objects="1" scenarios="1"/>'
        f"{_MARGINS}</worksheet>"
    )


def write_workbook(path: str | Path, sheet: Sheet) -> Path:
    """Write ``sheet`` as an .xlsx file, with a hidden sheet for the dropdowns' choices."""
    _check_name(sheet.name)
    if sheet.name.casefold() == CHOICES_SHEET.casefold():
        raise ValueError(f"{sheet.name!r} is the name of the hidden sheet.")
    parts = _Parts()
    choices, sources = [], []
    for dropdown in sheet.dropdowns:
        if not dropdown.choices or not all(dropdown.choices):
            raise ValueError("a dropdown needs choices, none of them empty.")
        first = len(choices) + 1
        choices += dropdown.choices
        sources.append(f"'{CHOICES_SHEET}'!$A${first}:$A${len(choices)}")
    main = _sheet_xml(sheet, parts, sources)
    hidden = _choices_xml(choices, parts) if choices else None
    shared = "".join(
        f'<si><t xml:space="preserve">{escape(text)}</t></si>' for text in parts.strings
    )
    sheets = [main, *([hidden] if hidden else [])]
    overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{n}.xml" ContentType="{_CONTENT}.worksheet+xml"/>'
        for n in range(1, len(sheets) + 1)
    )
    declaration = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    files = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{_CONTENT}.sheet.main+xml"/>'
            f"{overrides}"
            f'<Override PartName="/xl/styles.xml" ContentType="{_CONTENT}.styles+xml"/>'
            '<Override PartName="/xl/sharedStrings.xml" '
            f'ContentType="{_CONTENT}.sharedStrings+xml"/></Types>'
        ),
        "_rels/.rels": (
            f'<Relationships xmlns="{_PACKAGE_REL}"><Relationship Id="rId1" '
            f'Type="{_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>'
        ),
        "xl/workbook.xml": (
            f'<workbook xmlns="{MAIN}" xmlns:r="{_REL}"><bookViews>'
            '<workbookView activeTab="0"/></bookViews><sheets>'
            f'<sheet name={quoteattr(sheet.name)} sheetId="1" r:id="rId1"/>'
            + (
                f'<sheet name={quoteattr(CHOICES_SHEET)} sheetId="2" state="hidden" r:id="rId2"/>'
                if hidden
                else ""
            )
            + "</sheets></workbook>"
        ),
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships xmlns="{_PACKAGE_REL}">'
            + "".join(
                f'<Relationship Id="rId{n}" Type="{_REL}/worksheet" '
                f'Target="worksheets/sheet{n}.xml"/>'
                for n in range(1, len(sheets) + 1)
            )
            + f'<Relationship Id="rId{len(sheets) + 1}" Type="{_REL}/styles" '
            'Target="styles.xml"/>'
            f'<Relationship Id="rId{len(sheets) + 2}" Type="{_REL}/sharedStrings" '
            'Target="sharedStrings.xml"/></Relationships>'
        ),
        "xl/styles.xml": _styles_xml(parts.styles),
        "xl/sharedStrings.xml": (
            f'<sst xmlns="{MAIN}" count="{len(parts.strings)}" '
            f'uniqueCount="{len(parts.strings)}">{shared}</sst>'
        ),
        **{f"xl/worksheets/sheet{n}.xml": xml for n, xml in enumerate(sheets, start=1)},
    }
    path = Path(path)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, xml in files.items():
            info = zipfile.ZipInfo(name, date_time=_FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, declaration + xml)
    return path


# ------------------------------------------------------------------ reading


@dataclass(frozen=True)
class ReadSheet:
    """One sheet as read: its name, whether it is hidden, and its rows that have text, each
    with its row number and the text of its cells from column A."""

    name: str
    hidden: bool
    rows: tuple[tuple[int, tuple[str, ...]], ...]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _decode(text: str) -> str:
    return _ESCAPED.sub(lambda m: chr(int(m.group(1), 16)), text)


def _lines(text: str) -> str:
    """One kind of line break, as the CSV sheets have."""
    for other in ("\r\n", "\r", "\N{LINE SEPARATOR}", "\N{PARAGRAPH SEPARATOR}"):
        text = text.replace(other, "\n")
    return text


def _xml(archive: zipfile.ZipFile, name: str, path: Path) -> ElementTree.Element:
    try:
        info = archive.getinfo(name)
    except KeyError as exc:
        raise WorkbookError(f"{path} is not a complete workbook: {name} is missing.") from exc
    if info.file_size > MAX_PART:
        raise WorkbookError(f"{path} is too large to be a review sheet ({name}).")
    data = archive.read(name)
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise WorkbookError(f"{path} declares a document type in {name}; it is not read.")
    try:
        return ElementTree.fromstring(data)
    except ElementTree.ParseError as exc:
        raise WorkbookError(f"{path} is damaged: {name} can't be read ({exc}).") from exc


def _relations(archive: zipfile.ZipFile, part: str, path: Path) -> dict[str, tuple[str, str]]:
    """A part's relationships: id to (type, the target part's name in the archive)."""
    folder, name = posixpath.split(part)
    rels = posixpath.join(folder, "_rels", f"{name}.rels")
    if rels not in archive.namelist():
        return {}
    found = {}
    for rel in _xml(archive, rels, path):
        if _local(rel.tag) != "Relationship" or rel.get("TargetMode") == "External":
            continue
        target = rel.get("Target", "")
        if target.startswith("/"):
            target = target.lstrip("/")
        else:
            target = posixpath.normpath(posixpath.join(folder, target))
        found[rel.get("Id", "")] = (rel.get("Type", ""), target)
    return found


def _text(element: ElementTree.Element | None) -> str:
    """The text of a string item or an inline string, rich text included, phonetic runs
    (rPh) left out."""
    parts: list[str] = []

    def walk(node: ElementTree.Element) -> None:
        for child in node:
            name = _local(child.tag)
            if name == "t":
                parts.append(child.text or "")
            elif name != "rPh":
                walk(child)

    if element is not None:
        walk(element)
    return _decode("".join(parts))


def _column(ref: str) -> int:
    letters = re.match(r"[A-Za-z]+", ref)
    if not letters:
        raise ValueError(ref)
    index = 0
    for letter in letters.group().upper():
        index = index * 26 + ord(letter) - ord("A") + 1
    return index - 1


def _number(value: str) -> str:
    try:
        number = float(value)
    except ValueError:
        return value
    if number.is_integer() and abs(number) < 1e15:
        return str(int(number))
    return repr(number)


def _cell_text(cell: ElementTree.Element, shared: list[str], path: Path) -> str:
    kind = cell.get("t", "n")
    if kind == "inlineStr":
        return _lines(_text(next((c for c in cell if _local(c.tag) == "is"), None)))
    value = next((c.text or "" for c in cell if _local(c.tag) == "v"), "")
    if kind == "s":
        try:
            return _lines(shared[int(value)])
        except (ValueError, IndexError) as exc:
            raise WorkbookError(f"{path} is damaged: a cell names a missing text.") from exc
    if kind == "b":
        return "TRUE" if value.strip() == "1" else "FALSE"
    if kind in ("str", "e", "d"):
        return _lines(_decode(value))
    return _number(value) if value else ""


def _rows(root: ElementTree.Element, shared: list[str], path: Path) -> list:
    data = next((child for child in root if _local(child.tag) == "sheetData"), None)
    rows, number = [], 0
    for row in data if data is not None else ():
        if _local(row.tag) != "row":
            continue
        number = int(row.get("r") or number + 1)
        cells: dict[int, str] = {}
        column = -1
        for cell in row:
            if _local(cell.tag) != "c":
                continue
            ref = cell.get("r")
            column = _column(ref) if ref else column + 1
            text = _cell_text(cell, shared, path)
            if text:
                cells[column] = text
        if cells:
            rows.append((number, tuple(cells.get(n, "") for n in range(max(cells) + 1))))
    return rows


def _open(path: Path) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise WorkbookError(f"{path} is not an Excel workbook (.xlsx).") from exc


def _book(
    archive: zipfile.ZipFile, path: Path
) -> tuple[str, dict[str, tuple[str, str]], str | None]:
    """The workbook part's name, its relationships, and its shared strings part (or None)."""
    package = _relations(archive, "", path)  # _rels/.rels
    main = next(
        (target for kind, target in package.values() if kind.endswith("/officeDocument")),
        "xl/workbook.xml",
    )
    if main not in archive.namelist():
        raise WorkbookError(f"{path} is not an Excel workbook (.xlsx): it has no workbook.")
    relations = _relations(archive, main, path)
    strings_part = next(
        (target for kind, target in relations.values() if kind.endswith("/sharedStrings")),
        None,
    )
    if strings_part not in archive.namelist():
        strings_part = None
    return main, relations, strings_part


def _worksheets(
    archive: zipfile.ZipFile, main: str, relations: dict[str, tuple[str, str]], path: Path
) -> list[tuple[str, bool, str]]:
    """The workbook's worksheets in order: name, whether hidden, and the part's name."""
    found = []
    workbook = _xml(archive, main, path)
    listed = next((child for child in workbook if _local(child.tag) == "sheets"), ())
    for entry in listed:
        if _local(entry.tag) != "sheet":
            continue
        rel_id = next(
            (v for k, v in entry.attrib.items() if k.startswith("{") and _local(k) == "id"),
            "",
        )
        kind, target = relations.get(rel_id, ("", ""))
        if not kind.endswith("/worksheet"):
            continue  # a chart sheet or a dialog sheet: no cells
        hidden = entry.get("state", "visible") in ("hidden", "veryHidden")
        found.append((entry.get("name", ""), hidden, target))
    return found


def read_workbook(path: str | Path) -> list[ReadSheet]:
    """Every sheet of a workbook, in the workbook's order. Raises WorkbookError when the file
    is not a workbook or can't be read."""
    path = Path(path)
    with _open(path) as archive:
        main, relations, strings_part = _book(archive, path)
        shared = []
        if strings_part:
            strings = _xml(archive, strings_part, path)
            shared = [_text(item) for item in strings if _local(item.tag) == "si"]
        return [
            ReadSheet(name, hidden, tuple(_rows(_xml(archive, target, path), shared, path)))
            for name, hidden, target in _worksheets(archive, main, relations, path)
        ]


# ------------------------------------------------------------------ chosen columns only

#: The kind of a workbook's core properties (where its program writes when it was saved).
_CORE = "http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties"
_MODIFIED = "{http://purl.org/dc/terms/}modified"


def _stream(archive: zipfile.ZipFile, name: str, path: Path):
    """A part's XML as (event, element) pairs, start and end, read as a stream with defusedxml
    (no document type, no entities); the caller clears what it is done with."""
    try:
        info = archive.getinfo(name)
    except KeyError as exc:
        raise WorkbookError(f"{path} is not a complete workbook: {name} is missing.") from exc
    if info.file_size > MAX_PART:
        raise WorkbookError(f"{path} is too large to be a review sheet ({name}).")
    try:
        with archive.open(name) as part:
            yield from SafeTree.iterparse(part, events=("start", "end"), forbid_dtd=True)
    except DefusedXmlException as exc:
        raise WorkbookError(f"{path} declares a document type in {name}; it is not read.") from exc
    except ElementTree.ParseError as exc:
        raise WorkbookError(f"{path} is damaged: {name} can't be read ({exc}).") from exc


def _has_value(cell: ElementTree.Element) -> bool:
    """Whether a cell holds anything, decided without looking up its text: a shared string
    is only an index here, and an inline string counts when any of its runs is not empty."""
    if cell.get("t") == "inlineStr":
        return any(child.text for child in cell.iter() if _local(child.tag) == "t")
    return any((child.text or "").strip() for child in cell if _local(child.tag) == "v")


def read_columns(
    path: str | Path, read: tuple[int, ...], present: tuple[int, ...] = ()
) -> dict[int, tuple[dict[int, str], frozenset[int]]]:
    """Chosen cells of the first visible sheet, by row number (from 1): the text of the cells
    in the ``read`` columns (from 0 for column A; empty cells left out), and the ``present``
    columns whose cell holds anything.

    No other cell's text is ever looked up. The sheet and its shared strings are read as
    streams; only the shared strings that a ``read`` cell names are turned into text, and a
    ``present`` cell is decided from its own element (see :func:`_has_value`), so the words of
    a note column are never read."""
    path = Path(path)
    if set(read) & set(present):
        raise ValueError("a column is either read or checked for presence, not both.")
    rows: dict[int, tuple[dict[int, str], set[int]]] = {}
    wanted: dict[int, list[tuple[int, int]]] = {}  # shared string index -> its cells
    with _open(path) as archive:
        main, relations, strings_part = _book(archive, path)
        visible = [t for _, hidden, t in _worksheets(archive, main, relations, path) if not hidden]
        if not visible:
            raise WorkbookError(f"{path} has no visible sheet.")
        number, column = 0, -1
        for event, element in _stream(archive, visible[0], path):
            tag = _local(element.tag)
            if event == "start":
                if tag == "row":
                    number, column = int(element.get("r") or number + 1), -1
                continue
            if tag == "c":
                ref = element.get("r")
                column = _column(ref) if ref else column + 1
                if column in present or column in read:
                    texts, filled = rows.setdefault(number, ({}, set()))
                if column in present:
                    if _has_value(element):
                        filled.add(column)
                elif column in read and element.get("t") == "s":
                    value = next((c.text or "" for c in element if _local(c.tag) == "v"), "")
                    try:
                        wanted.setdefault(int(value), []).append((number, column))
                    except ValueError as exc:
                        raise WorkbookError(f"{path} is damaged: a cell names no text.") from exc
                elif column in read:
                    text = _cell_text(element, [], path)
                    if text:
                        texts[column] = text
                element.clear()
            elif tag == "row":
                element.clear()
        if wanted and not strings_part:
            raise WorkbookError(f"{path} is damaged: a cell names a missing text.")
        index = 0
        for event, element in _stream(archive, strings_part, path) if wanted else ():
            if event != "end" or _local(element.tag) != "si":
                continue
            cells = wanted.pop(index, ())
            text = _lines(_text(element)) if cells else ""
            for number, column in cells if text else ():
                rows[number][0][column] = text
            index += 1
            element.clear()
        if wanted:
            raise WorkbookError(f"{path} is damaged: a cell names a missing text.")
    return {n: (texts, frozenset(filled)) for n, (texts, filled) in sorted(rows.items())}


def saved_time(path: str | Path) -> str | None:
    """When the workbook was last saved, as its program wrote it in the core properties
    (``dcterms:modified``, an ISO 8601 time), or None when it wrote none. No other property
    is kept."""
    path = Path(path)
    with _open(path) as archive:
        package = _relations(archive, "", path)
        core = next((t for kind, t in package.values() if kind == _CORE), "docProps/core.xml")
        if core not in archive.namelist():
            return None
        stream = _stream(archive, core, path)
        try:
            for event, element in stream:
                if event == "end" and element.tag == _MODIFIED:
                    return (element.text or "").strip() or None
        finally:
            stream.close()
    return None


# ------------------------------------------------------------------ data workbooks

#: Excel's limits: rows in a sheet (the header included), characters in a cell, and columns.
MAX_ROWS, MAX_CELL, MAX_COLUMNS = 1_048_576, 32_767, 16_384


@dataclass(frozen=True)
class DataSheet:
    """A sheet of a data workbook: a header row and rows of cells, written as they come.

    A cell is a string (written as text), an int or a float (written as a number), or None or ""
    (left empty). The header row is bold and frozen when ``header`` is true.
    """

    name: str
    rows: object  # an iterable of lists of cells
    header: bool = True
    widths: tuple[float, ...] = ()


def _data_cell(ref: str, value: object, style: int) -> str:
    s = f' s="{style}"' if style else ""
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, (int, float)):
        return f'<c r="{ref}"{s}><v>{value!r}</v></c>'
    text = escape(_encode(str(value)))
    return f'<c r="{ref}"{s} t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>'


_DATA_STYLES = (
    f'<styleSheet xmlns="{MAIN}"><fonts count="2"><font><sz val="11"/><name val="Calibri"/>'
    '</font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
    '<fills count="2"><fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill></fills>'
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
    "</styleSheet>"
)


def write_data_workbook(path: str | Path, sheets: tuple[DataSheet, ...]) -> dict[str, int]:
    """Write a workbook of data sheets, row by row (no shared strings, no protection).

    The first sheet opens. Returns the rows written per sheet (the header included). Stops when a
    sheet passes Excel's rows or a cell its characters; the same bytes for the same rows."""
    names = [s.name for s in sheets]
    for name in names:
        _check_name(name)
    if not sheets or len({n.casefold() for n in names}) != len(names):
        raise ValueError(f"give one or more sheets with different names: {names}.")
    declaration = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    counts: dict[str, int] = {}
    path = Path(path)

    def part(archive: zipfile.ZipFile, name: str, xml: str) -> None:
        info = zipfile.ZipInfo(name, date_time=_FIXED_TIME)
        info.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(info, declaration + xml)

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        overrides = "".join(
            f'<Override PartName="/xl/worksheets/sheet{n}.xml" '
            f'ContentType="{_CONTENT}.worksheet+xml"/>'
            for n in range(1, len(sheets) + 1)
        )
        part(
            archive,
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{_CONTENT}.sheet.main+xml"/>'
            f'{overrides}<Override PartName="/xl/styles.xml" '
            f'ContentType="{_CONTENT}.styles+xml"/></Types>',
        )
        part(
            archive,
            "_rels/.rels",
            f'<Relationships xmlns="{_PACKAGE_REL}"><Relationship Id="rId1" '
            f'Type="{_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        )
        part(
            archive,
            "xl/workbook.xml",
            f'<workbook xmlns="{MAIN}" xmlns:r="{_REL}"><bookViews><workbookView activeTab="0"/>'
            "</bookViews><sheets>"
            + "".join(
                f'<sheet name={quoteattr(name)} sheetId="{n}" r:id="rId{n}"/>'
                for n, name in enumerate(names, start=1)
            )
            + "</sheets></workbook>",
        )
        part(
            archive,
            "xl/_rels/workbook.xml.rels",
            f'<Relationships xmlns="{_PACKAGE_REL}">'
            + "".join(
                f'<Relationship Id="rId{n}" Type="{_REL}/worksheet" '
                f'Target="worksheets/sheet{n}.xml"/>'
                for n in range(1, len(sheets) + 1)
            )
            + f'<Relationship Id="rId{len(sheets) + 1}" Type="{_REL}/styles" '
            'Target="styles.xml"/></Relationships>',
        )
        part(archive, "xl/styles.xml", _DATA_STYLES)
        for n, sheet in enumerate(sheets, start=1):
            info = zipfile.ZipInfo(f"xl/worksheets/sheet{n}.xml", date_time=_FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            with archive.open(info, "w", force_zip64=True) as out:
                tab = ' tabSelected="1"' if n == 1 else ""
                view = f'<sheetView{tab} workbookViewId="0">'
                if sheet.header:
                    view += '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" '
                    view += 'state="frozen"/>'
                cols = "".join(
                    f'<col min="{i}" max="{i}" width="{w:g}" customWidth="1"/>'
                    for i, w in enumerate(sheet.widths, start=1)
                )
                out.write(
                    (
                        f'{declaration}<worksheet xmlns="{MAIN}" xmlns:r="{_REL}"><sheetViews>'
                        f"{view}</sheetView></sheetViews>"
                        f"{f'<cols>{cols}</cols>' if cols else ''}<sheetData>"
                    ).encode()
                )
                number = 0
                for number, row in enumerate(sheet.rows, start=1):
                    if number > MAX_ROWS:
                        raise WorkbookError(
                            f"{path.name}, sheet {sheet.name!r}: more than {MAX_ROWS:,} rows, "
                            "Excel's limit."
                        )
                    style = 1 if sheet.header and number == 1 else 0
                    if len(row) > MAX_COLUMNS:
                        raise WorkbookError(
                            f"{path.name}, sheet {sheet.name!r}, row {number}: {len(row):,} "
                            f"columns, over Excel's {MAX_COLUMNS:,}."
                        )
                    cells = []
                    for i, value in enumerate(row):
                        if isinstance(value, str) and len(value) > MAX_CELL:
                            raise WorkbookError(
                                f"{path.name}, sheet {sheet.name!r}, row {number}: a cell of "
                                f"{len(value):,} characters, over Excel's {MAX_CELL:,}."
                            )
                        cells.append(_data_cell(f"{column_name(i)}{number}", value, style))
                    out.write(f'<row r="{number}">{"".join(cells)}</row>'.encode())
                out.write(f"</sheetData>{_MARGINS}</worksheet>".encode())
                counts[sheet.name] = number
    return counts


def read_data_rows(path: str | Path, sheet_number: int):
    """The cells of one sheet of a data workbook, row by row, as text (numbers as written).

    Reads the part as a stream with defusedxml, so a large sheet is never held whole. Empty
    cells read as ""; each row is padded to its last written cell."""
    path = Path(path)
    with (
        zipfile.ZipFile(path) as archive,
        archive.open(f"xl/worksheets/sheet{sheet_number}.xml") as part,
    ):
        row: list[str] = []
        for _event, element in SafeTree.iterparse(part, events=("end",)):
            tag = _local(element.tag)
            if tag == "c":
                at = _column(element.get("r", "A1"))
                if element.get("t") == "inlineStr":
                    value = "".join(t.text or "" for t in element.iter(f"{{{MAIN}}}t"))
                    value = _decode(value)
                else:
                    v = element.find(f"{{{MAIN}}}v")
                    value = v.text or "" if v is not None else ""
                row += [""] * (at - len(row))
                row.append(value)
            elif tag == "row":
                yield row
                row = []
                element.clear()

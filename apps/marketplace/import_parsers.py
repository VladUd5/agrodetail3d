"""Bounded parsers for untrusted marketplace price-list uploads."""

import csv
import hashlib
import posixpath
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import PurePath
from typing import Protocol
from xml.etree.ElementTree import Element, ParseError, TreeBuilder
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

from defusedxml.common import DefusedXmlException  # type: ignore[import-untyped]
from defusedxml.ElementTree import DefusedXMLParser  # type: ignore[import-untyped]
from django.core.files.uploadedfile import UploadedFile
from openpyxl import load_workbook  # type: ignore[import-untyped]
from openpyxl.formula.tokenizer import TokenizerError  # type: ignore[import-untyped]
from openpyxl.utils.exceptions import InvalidFileException  # type: ignore[import-untyped]
from openpyxl.xml.constants import (  # type: ignore[import-untyped]
    CONTYPES_NS,
    PKG_REL_NS,
    REL_NS,
    SHEET_MAIN_NS,
)

PRODUCT_HEADERS = (
    "seller_sku",
    "part_id",
    "price_rubles",
    "stock",
    "lead_time_days",
    "description",
)
SERVICE_HEADERS = (
    "service_code",
    "title",
    "technology",
    "material",
    "pricing_type",
    "price_rubles",
    "lead_time_days",
    "description",
    "limitations",
)

MAX_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_DATA_ROWS = 1000
MAX_DIAGNOSTICS = 500
_MAX_CSV_LINES = 5000
_MAX_SHEET_ROWS = 5001
_MAX_SHEET_COLUMNS = len(SERVICE_HEADERS)
_MAX_CELL_CHARS = 2000
_MAX_EXPANDED_BYTES = 16 * 1024 * 1024
_MAX_ARCHIVE_MEMBERS = 128
_MAX_XML_ELEMENTS = 150_000
_MAX_XML_DEPTH = 64

_FREE_TEXT = {"description", "limitations"}
_NUMERIC_FIELDS = {"price_rubles", "stock", "lead_time_days"}
_SHEET = f"{{{SHEET_MAIN_NS}}}"
_CONTENT_TYPES = f"{{{CONTYPES_NS}}}"
_RELATIONSHIPS = f"{{{PKG_REL_NS}}}"
_ALLOWED_XML_PART = re.compile(
    r"docProps/(?:app|core|custom)\.xml"
    r"|xl/(?:workbook|styles|sharedStrings|theme/theme[0-9]+|worksheets/sheet[0-9]+)\.xml"
    r"|_rels/\.rels|xl/_rels/workbook\.xml\.rels"
)
_WORKSHEET_PART = re.compile(r"xl/worksheets/sheet[0-9]+\.xml")
_OFFICE_MIME = "application/vnd.openxmlformats-officedocument."
_WORKBOOK_MIME = _OFFICE_MIME + "spreadsheetml.sheet.main+xml"
_WORKSHEET_MIME = _OFFICE_MIME + "spreadsheetml.worksheet+xml"
_ALLOWED_MIME = {
    "application/xml",
    _WORKBOOK_MIME,
    _WORKSHEET_MIME,
    _OFFICE_MIME + "spreadsheetml.styles+xml",
    _OFFICE_MIME + "spreadsheetml.sharedStrings+xml",
    _OFFICE_MIME + "theme+xml",
    _OFFICE_MIME + "extended-properties+xml",
    _OFFICE_MIME + "custom-properties+xml",
    "application/vnd.openxmlformats-package.core-properties+xml",
    "application/vnd.openxmlformats-package.relationships+xml",
}
_ALLOWED_RELATIONSHIP = {
    f"{REL_NS}/{kind}"
    for kind in (
        "officeDocument",
        "extended-properties",
        "custom-properties",
        "worksheet",
        "styles",
        "theme",
        "sharedStrings",
    )
} | {"http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties"}
_COORDINATE = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})")
_ROW_INDEX = re.compile(r"[1-9][0-9]{0,6}")
_XML_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]{1,4})?")
_TEXT_PRICE = re.compile(r"-?[0-9]+(?:[.,][0-9]{1,2})?")
_TEXT_INTEGER = re.compile(r"-?[0-9]+")
_XLSX_ERRORS = (
    BadZipFile,
    DefusedXmlException,
    InvalidFileException,
    TokenizerError,
    ParseError,
    OSError,
    ZlibError,
    ValueError,
    TypeError,
    LookupError,
    OverflowError,
    AttributeError,
    NotImplementedError,
    SyntaxError,
    EOFError,
    StopIteration,
)


@dataclass(frozen=True)
class Diagnostic:
    row_number: int
    column: str
    code: str
    message: str


@dataclass(frozen=True)
class ParsedRow:
    number: int
    values: dict[str, str]


@dataclass
class ParsedImport:
    file_format: str
    file_sha256: str
    row_count: int = 0
    rows: list[ParsedRow] = field(default_factory=list)
    errors: list[Diagnostic] = field(default_factory=list)

    def add_error(self, row: int, column: str, code: str, message: str) -> None:
        if len(self.errors) < MAX_DIAGNOSTICS:
            self.errors.append(Diagnostic(row, column, code, message))
        elif len(self.errors) == MAX_DIAGNOSTICS:
            self.errors.append(
                Diagnostic(0, "", "diagnostics_truncated", "Показаны первые 500 ошибок.")
            )


class _WorkbookError(ValueError):
    """Unsafe, unrecognized or malformed workbook structure."""


class _SheetBoundsError(_WorkbookError):
    def __init__(self, number: int, *, too_many_rows: bool) -> None:
        self.number = number
        self.too_many_rows = too_many_rows


class _BoundedXMLTree(TreeBuilder):
    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.elements = 0

    def start(self, tag: str, attrs: dict[str, str]) -> Element:
        self.depth += 1
        self.elements += 1
        if self.depth > _MAX_XML_DEPTH or self.elements > _MAX_XML_ELEMENTS:
            raise _WorkbookError
        return super().start(tag, attrs)

    def end(self, tag: str) -> Element:
        self.depth -= 1
        return super().end(tag)


def parse_import_file(upload: UploadedFile, kind: str) -> ParsedImport:
    schema = {"product": PRODUCT_HEADERS, "service": SERVICE_HEADERS}[kind]
    suffix = PurePath(upload.name or "").suffix.lower()
    file_format = suffix[1:] if suffix in {".csv", ".xlsx"} else ""
    upload.seek(0)
    content = upload.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        result = ParsedImport(file_format, "")
        result.add_error(0, "", "file_size", "Размер файла не должен превышать 2 МиБ.")
        return result

    result = ParsedImport(file_format, hashlib.sha256(content).hexdigest())
    if not file_format:
        result.add_error(0, "", "unsupported_format", "Выберите файл CSV или XLSX.")
    elif not content:
        _empty_file(result)
    elif file_format == "csv":
        _parse_csv(content, schema, result)
    else:
        _parse_xlsx(content, schema, result)
    return result


def _empty_file(result: ParsedImport) -> None:
    result.add_error(0, "", "empty_file", "В файле нет строк с данными.")


def _bad_header(result: ParsedImport) -> None:
    result.add_error(
        1,
        "",
        "header",
        "В первой строке укажите все заголовки шаблона без повторов и лишних столбцов.",
    )


def _row_limit(result: ParsedImport, number: int) -> None:
    result.add_error(number, "", "row_limit", "Превышено допустимое число строк в файле.")


def _count_row(result: ParsedImport, number: int) -> bool:
    result.row_count += 1
    if result.row_count <= MAX_DATA_ROWS:
        return True
    _row_limit(result, number)
    return False


def _validate_text(result: ParsedImport, number: int, column: str, value: str) -> bool:
    too_long = len(value) > _MAX_CELL_CHARS
    if too_long:
        result.add_error(
            number, column, "cell_length", "В ячейке не должно быть более 2000 знаков."
        )
    has_control = any(
        unicodedata.category(char) == "Cc" and not (column in _FREE_TEXT and char in "\t\r\n")
        for char in value
    )
    if has_control:
        result.add_error(
            number, column, "cell_control", "В ячейке недопустимый управляющий символ."
        )
    return not too_long and not has_control


def _valid_header(values: tuple[str, ...], schema: tuple[str, ...]) -> bool:
    return len(values) == len(schema) and set(values) == set(schema)


def _csv_header(stream: StringIO, schema: tuple[str, ...]) -> tuple[str, tuple[str, ...]] | None:
    matches = []
    for delimiter in (",", ";"):
        stream.seek(0)
        reader = csv.reader(stream, delimiter=delimiter, strict=True)
        try:
            values = tuple(next(reader, []))
        except csv.Error:
            continue
        if reader.line_num == 1 and not any(
            unicodedata.category(char) == "Cc" and char not in "\t"
            for value in values
            for char in value
        ):
            header = tuple(value.strip() for value in values)
            if _valid_header(header, schema):
                matches.append((delimiter, header))
    return matches[0] if len(matches) == 1 else None


def _parse_csv(content: bytes, schema: tuple[str, ...], result: ParsedImport) -> None:
    try:
        source = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        result.add_error(0, "", "encoding", "Файл CSV должен быть в кодировке UTF-8.")
        return
    if not source.strip(" \t\n\r"):
        _empty_file(result)
        return

    stream = StringIO(source, newline="")
    contract = _csv_header(stream, schema)
    if contract is None:
        _bad_header(result)
        return

    delimiter, header = contract
    stream.seek(0)
    reader = csv.reader(stream, delimiter=delimiter, strict=True)
    next(reader)  # header validated against this exact delimiter
    record_start = stream.tell()
    number = 2

    # csv.reader(strict=True) still accepts literal quotes inside unquoted fields.
    separator = re.escape(delimiter)
    csv_field = rf'(?>"(?:[^"]|"")*"|[^{separator}"\r\n]*)'
    quoted_record = re.compile(rf"{csv_field}(?:{separator}{csv_field})*(?:\r\n|\r|\n)?")

    try:
        for values in reader:
            record_end = stream.tell()
            record = source[record_start:record_end]
            if reader.line_num > _MAX_CSV_LINES:
                _row_limit(result, _MAX_CSV_LINES + 1)
                return
            if '"' in record and not quoted_record.fullmatch(record):
                _bad_csv_record(result, number)
                return
            if any(value.strip(" ") for value in values):
                if not _count_row(result, number):
                    return
                _add_csv_row(result, number, header, values)
            record_start = record_end
            number = reader.line_num + 1
    except csv.Error:
        _bad_csv_record(result, number)
        return
    if not result.row_count:
        _empty_file(result)


def _bad_csv_record(result: ParsedImport, number: int) -> None:
    result.add_error(number, "", "malformed_csv", "Проверьте кавычки и размер полей в строке CSV.")


def _bad_row_shape(result: ParsedImport, number: int) -> None:
    result.add_error(number, "", "row_shape", "Столбцы строки не соответствуют заголовку.")


def _add_csv_row(
    result: ParsedImport, number: int, header: tuple[str, ...], values: list[str]
) -> None:
    if len(header) != len(values):
        _bad_row_shape(result, number)
        return
    row_values = dict(zip(header, values, strict=True))
    valid = True
    for column, value in row_values.items():
        valid = _validate_text(result, number, column, value) and valid
    if valid:
        result.rows.append(ParsedRow(number, row_values))


def _read_xml(archive: ZipFile) -> dict[str, Element]:
    members = archive.infolist()
    names = [info.orig_filename for info in members]
    if (
        len(members) > _MAX_ARCHIVE_MEMBERS
        or len(set(names)) != len(names)
        or sum(info.file_size for info in members) > _MAX_EXPANDED_BYTES
    ):
        raise _WorkbookError

    roots = {}
    for info in members:
        name = info.orig_filename
        if (
            (name != "[Content_Types].xml" and not _ALLOWED_XML_PART.fullmatch(name))
            or info.flag_bits & 1
            or info.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
            or (info.file_size > 4096 and info.file_size > 200 * info.compress_size)
        ):
            raise _WorkbookError
        with archive.open(info) as member:
            payload = member.read(info.file_size + 1)
        if len(payload) != info.file_size:
            raise _WorkbookError

        parser = DefusedXMLParser(target=_BoundedXMLTree(), forbid_dtd=True)
        parser.feed(payload)
        roots[name] = parser.close()
    return roots


def _worksheet_part(roots: dict[str, Element]) -> Element:
    types = roots["[Content_Types].xml"]
    if types.tag != _CONTENT_TYPES + "Types":
        raise _WorkbookError

    overrides = {}
    for item in types:
        content_type = item.get("ContentType")
        if content_type not in _ALLOWED_MIME:
            raise _WorkbookError
        if item.tag == _CONTENT_TYPES + "Override":
            path = item.attrib["PartName"].removeprefix("/")
            if path not in roots or path in overrides:
                raise _WorkbookError
            overrides[path] = content_type
        elif item.tag != _CONTENT_TYPES + "Default":
            raise _WorkbookError

    workbook_name = "xl/workbook.xml"
    if overrides.get(workbook_name) != _WORKBOOK_MIME:
        raise _WorkbookError
    workbook = roots[workbook_name]
    sheet_groups = workbook.findall(_SHEET + "sheets")
    if (
        workbook.tag != _SHEET + "workbook"
        or len(sheet_groups) != 1
        or workbook.find(_SHEET + "externalReferences") is not None
    ):
        raise _WorkbookError
    sheets = list(sheet_groups[0])
    if len(sheets) != 1 or sheets[0].tag != _SHEET + "sheet":
        raise _WorkbookError

    root_links = _relationships(roots, "_rels/.rels", "")
    workbook_links = _relationships(roots, "xl/_rels/workbook.xml.rels", "xl")
    if [path for kind, path in root_links.values() if kind == REL_NS + "/officeDocument"] != [
        workbook_name
    ]:
        raise _WorkbookError
    kind, worksheet_name = workbook_links[sheets[0].attrib[f"{{{REL_NS}}}id"]]
    if (
        kind != REL_NS + "/worksheet"
        or overrides.get(worksheet_name) != _WORKSHEET_MIME
        or [name for name in roots if _WORKSHEET_PART.fullmatch(name)] != [worksheet_name]
        or roots[worksheet_name].tag != _SHEET + "worksheet"
    ):
        raise _WorkbookError
    return roots[worksheet_name]


def _relationships(
    roots: dict[str, Element], name: str, directory: str
) -> dict[str, tuple[str, str]]:
    root = roots[name]
    if root.tag != _RELATIONSHIPS + "Relationships":
        raise _WorkbookError
    links = {}
    for link in root:
        identity = link.attrib["Id"]
        kind = link.attrib["Type"]
        target = link.attrib["Target"]
        path = target[1:] if target.startswith("/") else posixpath.join(directory, target)
        if (
            link.tag != _RELATIONSHIPS + "Relationship"
            or identity in links
            or kind not in _ALLOWED_RELATIONSHIP
            or link.get("TargetMode") not in {None, "Internal"}
            or path not in roots
        ):
            raise _WorkbookError
        links[identity] = (kind, path)
    return links


def _sheet_layout(sheet: Element) -> tuple[int, dict[tuple[int, int], str]]:
    disabled_tags = {"mergeCell", "oleObjects", "controls", "legacyDrawing"}
    if any(next(sheet.iter(_SHEET + name), None) is not None for name in disabled_tags):
        raise _WorkbookError

    row_tag = _SHEET + "row"
    cell_tag = _SHEET + "c"
    sheet_data = sheet.findall(_SHEET + "sheetData")
    if len(sheet_data) != 1:
        raise _WorkbookError

    row_number = row_count = cell_count = 0
    numbers = {}
    for row in sheet_data[0]:
        index = row.get("r", str(row_number + 1))
        if row.tag != row_tag or not _ROW_INDEX.fullmatch(index) or int(index) <= row_number:
            raise _WorkbookError
        row_number = int(index)
        if row_number > _MAX_SHEET_ROWS:
            raise _SheetBoundsError(row_number, too_many_rows=True)
        row_count += 1

        column_number = 0
        for cell in row:
            if cell.tag != cell_tag:
                raise _WorkbookError
            cell_count += 1
            coordinate = cell.get("r")
            column = column_number + 1
            if coordinate is not None:
                match = _COORDINATE.fullmatch(coordinate)
                if match is None:
                    raise _WorkbookError
                letters, index = match.groups()
                if int(index) > _MAX_SHEET_ROWS:
                    raise _SheetBoundsError(int(index), too_many_rows=True)
                if int(index) != row_number:
                    raise _WorkbookError
                if len(letters) != 1:
                    raise _SheetBoundsError(row_number, too_many_rows=False)
                column = ord(letters) - ord("A") + 1
                if column <= column_number:
                    raise _WorkbookError
            if column > _MAX_SHEET_COLUMNS:
                raise _SheetBoundsError(row_number, too_many_rows=False)
            column_number = column
            value = cell.findtext(_SHEET + "v")
            if value and cell.get("t", "n") == "n" and cell.find(_SHEET + "f") is None:
                if (
                    len(value) > 64
                    or not _XML_NUMBER.fullmatch(value)
                    or Decimal(value).adjusted() >= 308
                ):
                    raise _WorkbookError
                numbers[row_number, column_number] = value

    # The downstream reader recognizes row tags by name even if nested elsewhere.
    if row_count != sum(1 for _ in sheet.iter(row_tag)) or cell_count != sum(
        1 for _ in sheet.iter(cell_tag)
    ):
        raise _WorkbookError
    return row_number, numbers


def _parse_xlsx(content: bytes, schema: tuple[str, ...], result: ParsedImport) -> None:
    try:
        if not content.startswith(b"PK\x03\x04"):
            raise _WorkbookError
        with ZipFile(BytesIO(content)) as archive:
            last_row, numbers = _sheet_layout(_worksheet_part(_read_xml(archive)))

        with BytesIO(content) as source:
            workbook = load_workbook(source, read_only=True, data_only=False, keep_links=False)
            try:
                if len(workbook.sheetnames) != 1 or len(workbook.worksheets) != 1:
                    raise _WorkbookError
                if last_row < 1:
                    _empty_file(result)
                    return
                rows = workbook.worksheets[0].iter_rows(
                    min_row=1, min_col=1, max_row=last_row, max_col=_MAX_SHEET_COLUMNS
                )
                try:
                    _read_sheet(rows, numbers, schema, result)
                finally:
                    rows.close()
            finally:
                workbook.close()
    except _SheetBoundsError as error:
        if error.too_many_rows:
            _row_limit(result, error.number)
        else:
            _bad_row_shape(result, error.number)
    except _XLSX_ERRORS:
        result.add_error(
            0, "", "archive", "Файл XLSX повреждён или содержит неподдерживаемые данные."
        )


class _ReadCell(Protocol):
    @property
    def value(self) -> object: ...
    @property
    def data_type(self) -> str: ...


def _read_sheet(
    rows: Iterator[tuple[_ReadCell, ...]],
    numbers: dict[tuple[int, int], str],
    schema: tuple[str, ...],
    result: ParsedImport,
) -> None:
    first_row = next(rows)
    active_header = first_row[: len(schema)]
    if any(cell.data_type != "s" or not isinstance(cell.value, str) for cell in active_header):
        _bad_header(result)
        return
    header = tuple(str(cell.value).strip() for cell in active_header)
    if not _valid_header(header, schema) or any(
        cell.value is not None for cell in first_row[len(schema) :]
    ):
        _bad_header(result)
        return
    for cell in active_header:
        if any(unicodedata.category(char) == "Cc" and char != "\t" for char in str(cell.value)):
            _bad_header(result)
            return

    for number, cells in enumerate(rows, 2):
        if all(
            (cell.value is None or cell.value == "") and cell.data_type in {"n", "s", "inlineStr"}
            for cell in cells
        ):
            continue
        if not _count_row(result, number):
            return
        if any(cell.value is not None for cell in cells[len(schema) :]):
            _bad_row_shape(result, number)
            continue
        values = {}
        for column_number, (column, cell) in enumerate(
            zip(header, cells[: len(schema)], strict=True), 1
        ):
            value = _xlsx_value(result, number, column, cell, numbers.get((number, column_number)))
            if value is not None:
                values[column] = value
        if len(values) == len(header):
            result.rows.append(ParsedRow(number, values))
    if not result.row_count:
        _empty_file(result)


def _xlsx_value(
    result: ParsedImport, number: int, column: str, cell: _ReadCell, raw_number: str | None
) -> str | None:
    if cell.data_type == "f":
        result.add_error(number, column, "formula", "В ячейке не должно быть формулы.")
        return None
    if cell.data_type not in {"s", "inlineStr", "n"}:
        result.add_error(
            number,
            column,
            "cell_type",
            "Укажите текст или число вместо даты, ошибки или логического значения.",
        )
        return None
    if cell.value is None:
        return ""

    if isinstance(cell.value, str):
        if not _validate_text(result, number, column, cell.value):
            return None
        if column not in _NUMERIC_FIELDS:
            return cell.value
        value = cell.value.strip()
    elif column not in _NUMERIC_FIELDS:
        result.add_error(
            number, column, "cell_type", "Укажите значение в ячейке текстового формата Excel."
        )
        return None
    else:
        if raw_number is None:
            raise _WorkbookError
        value = _decimal_as_text(raw_number)
    pattern = _TEXT_PRICE if column == "price_rubles" else _TEXT_INTEGER
    if not value or pattern.fullmatch(value):
        return value
    result.add_error(number, column, "cell_type", "Укажите число в формате столбца.")
    return None


def _decimal_as_text(raw: str) -> str:
    # Keep the OOXML decimal lexeme instead of round-tripping the float returned by openpyxl.
    value = Decimal(raw)
    if value.is_zero():
        return "0"
    if abs(value.adjusted()) > 32:
        return raw  # Integer/price syntax or the business range validator will reject it.
    output = format(value, "f")
    return output.rstrip("0").rstrip(".") if "." in output else output

import hashlib
import io
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

PRODUCT_HEADER = b"seller_sku,part_id,price_rubles,stock,lead_time_days,description"
SERVICE_HEADER = "service_code,title,technology,material,pricing_type,price_rubles,lead_time_days,description,limitations"
PRODUCT_DATA = b"000A,00000000-0000-0000-0000-000000000000,10.50,0,2,Demo"


@pytest.fixture
def parse():
    from apps.marketplace import import_parsers

    def parse_file(data, kind="product", filename="demo.csv"):
        return import_parsers.parse_import_file(SimpleUploadedFile(filename, data), kind)

    return parse_file


def workbook_bytes(*rows, extra_sheet=False):
    from openpyxl import Workbook  # type: ignore[import-untyped]

    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    if extra_sheet:
        workbook.create_sheet("hidden").sheet_state = "hidden"
    output = io.BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def repackage_xlsx(data, *, replacements=None, extra=()):
    output = io.BytesIO()
    with ZipFile(io.BytesIO(data)) as source, ZipFile(output, "w", ZIP_DEFLATED) as target:
        for name in source.namelist():
            payload = source.read(name)
            if replacements and name in replacements:
                before, after = replacements[name]
                assert before in payload
                payload = payload.replace(before, after)
            target.writestr(name, payload)
        for name, payload in extra:
            target.writestr(name, payload)
    return output.getvalue()


@pytest.mark.parametrize("delimiter", [b",", b";"])
def test_csv_retains_multiline_start_row_and_normalizes_reordered_headers(parse, delimiter):
    header = b" description ,seller_sku, part_id,price_rubles,stock,lead_time_days"
    first = delimiter.join([b'"Demo\nsecond line"', b"000A", b"P", b'"10,05"', b"0", b"2"])
    second = delimiter.join([b'"=1+1"', b"000B", b"P", b"0", b"1", b"4"])
    data = b"\xef\xbb\xbf" + b"\r\n".join(
        [header.replace(b",", delimiter), first, b"", second, b""]
    )
    result = parse(data)

    assert result.file_sha256 == hashlib.sha256(data).hexdigest()
    assert (result.file_format, result.row_count, result.errors) == ("csv", 2, [])
    assert [row.number for row in result.rows] == [2, 5]
    assert result.rows[0].values == {
        "description": "Demo\nsecond line",
        "seller_sku": "000A",
        "part_id": "P",
        "price_rubles": "10,05",
        "stock": "0",
        "lead_time_days": "2",
    }
    assert result.rows[1].values["description"] == "=1+1"


@pytest.mark.parametrize(
    ("data", "code", "row", "column"),
    [
        (b"", "empty_file", 0, ""),
        (PRODUCT_HEADER, "empty_file", 0, ""),
        (PRODUCT_HEADER.replace(b"stock", b"seller_sku"), "header", 1, ""),
        (PRODUCT_HEADER.replace(b"stock", b"active"), "header", 1, ""),
        (PRODUCT_HEADER + b"\n000A,P,1,2", "row_shape", 2, ""),
        (PRODUCT_HEADER + b'\n000A,P,1,2,3,"unfinished', "malformed_csv", 2, ""),
        (PRODUCT_HEADER + b'\n000A,P,1,2,3,demo"broken', "malformed_csv", 2, ""),
        (PRODUCT_HEADER + b"\n000A,P,1,2,3,\xff", "encoding", 0, ""),
        (PRODUCT_HEADER + b"\n000A,P,1,2,3,\x00", "cell_control", 2, "description"),
        (PRODUCT_HEADER + b"\n000A,P,1,2,3,\x1f", "cell_control", 2, "description"),
        (PRODUCT_HEADER + b"\n00\t0A,P,1,2,3,Demo", "cell_control", 2, "seller_sku"),
        (PRODUCT_HEADER + b"\n000A,P,1,2,3," + b"x" * 2001, "cell_length", 2, "description"),
        (PRODUCT_HEADER + (b"\n" + PRODUCT_DATA) * 1001, "row_limit", 1002, ""),
        (PRODUCT_HEADER + b"\n" * 5001, "row_limit", 5001, ""),
    ],
)
def test_csv_rejects_unsafe_or_malformed_content(parse, data, code, row, column):
    errors = parse(data).errors
    assert (errors[0].code, errors[0].row_number, errors[0].column) == (code, row, column)


def test_rejects_mismatched_unsupported_and_oversized_uploads(parse):
    errors = parse(PRODUCT_HEADER, filename="demo.xlsx").errors
    assert errors[0].code == "archive"
    errors = parse(PRODUCT_HEADER, filename="demo.xlsm").errors
    assert errors[0].code == "unsupported_format"
    errors = parse(b" " * (2 * 1024 * 1024 + 1)).errors
    assert errors[0].code == "file_size"


def test_csv_bounds_diagnostic_count(parse):
    errors = parse(PRODUCT_HEADER + b"\n000A,P" * 1000).errors
    assert len(errors) == 501
    assert errors[-1].code == "diagnostics_truncated"


def test_xlsx_preserves_text_keys_and_numeric_values_with_small_reported_dimension(parse):
    header = SERVICE_HEADER.split(",")
    data = workbook_bytes(
        header,
        ["000A", "Demo", "CNC", "", "FIXED", 10.25, 0, "Demo\ttext", None],
        [None] * 9,
        ["000a", "Demo2", "CNC", "", "ON_REQUEST", None, None, None, None],
    )
    data = repackage_xlsx(data, replacements={"xl/worksheets/sheet1.xml": (b"A1:I4", b"A1:A1")})

    result = parse(data, "service", "demo.xlsx")
    assert result.errors == []
    assert result.file_format == "xlsx"
    assert result.row_count == 2
    assert [row.number for row in result.rows] == [2, 4]
    assert result.rows[0].values["service_code"] == "000A"
    assert result.rows[0].values["price_rubles"] == "10.25"
    assert result.rows[0].values["lead_time_days"] == "0"
    assert result.rows[1].values["service_code"] == "000a"
    assert result.rows[1].values["price_rubles"] == ""


@pytest.mark.parametrize(
    ("row", "code", "column"),
    [
        ([5, "P", 0, 2, 3, ""], "cell_type", "seller_sku"),
        (["0001", 5, 0, 2, 3, ""], "cell_type", "part_id"),
        (["0001", "P", 1.001, 2, 3, ""], "cell_type", "price_rubles"),
        (["0001", "P", 1, 2.5, 3, ""], "cell_type", "stock"),
        (["0001", "P", 1, 2, 3, True], "cell_type", "description"),
        (["0001", "P", 1, 2, 3, "#DIV/0!"], "cell_type", "description"),
        (["0001", "P", "=1+1", 2, 3, ""], "formula", "price_rubles"),
        (["0001", "P", "1e2", 2, 3, ""], "cell_type", "price_rubles"),
    ],
)
def test_xlsx_rejects_special_or_wrongly_typed_cells(parse, row, code, column):
    data = workbook_bytes(PRODUCT_HEADER.decode().split(","), row)
    errors = parse(data, filename="demo.xlsx").errors
    assert (errors[0].code, errors[0].row_number, errors[0].column) == (code, 2, column)


def test_xlsx_rejects_dates(parse):
    from datetime import date

    data = workbook_bytes(
        PRODUCT_HEADER.decode().split(","), ["0001", "P", 1, 2, date(2026, 1, 1), ""]
    )
    errors = parse(data, filename="demo.xlsx").errors
    assert (errors[0].code, errors[0].row_number, errors[0].column) == (
        "cell_type",
        2,
        "lead_time_days",
    )


def test_xlsx_rejects_additional_hidden_sheet(parse):
    data = workbook_bytes(PRODUCT_HEADER.decode().split(","), extra_sheet=True)
    assert parse(data, filename="demo.xlsx").errors[0].code == "archive"


@pytest.mark.parametrize(
    ("before", "after", "code"),
    [
        (b'<row r="2">', b'<row r="2"/ broken', "archive"),
        (
            b"<worksheet ",
            b'<!DOCTYPE worksheet [<!ENTITY p SYSTEM "file:///nope">]><worksheet ',
            "archive",
        ),
        (
            b"</worksheet>",
            b'<mergeCells><mergeCell ref="A1:B1"/></mergeCells></worksheet>',
            "archive",
        ),
        (b'r="A2"', b'r="J2"', "row_shape"),
        (b'<row r="2">', b'<row r="5002">', "row_limit"),
        (b'r="A2"', b'r="A5002"', "row_limit"),
    ],
)
def test_xlsx_rejects_malformed_or_oversized_actual_worksheet(parse, before, after, code):
    data = workbook_bytes(PRODUCT_HEADER.decode().split(","), ["0001", "P", 1, 2, 3, ""])
    data = repackage_xlsx(data, replacements={"xl/worksheets/sheet1.xml": (before, after)})
    assert parse(data, filename="demo.xlsx").errors[0].code == code


def test_xlsx_rejects_cached_formula(parse):
    data = workbook_bytes(PRODUCT_HEADER.decode().split(","), ["0001", "P", "=1+1", 2, 3, ""])
    data = repackage_xlsx(
        data, replacements={"xl/worksheets/sheet1.xml": (b"</f><v />", b"</f><v>2</v>")}
    )
    assert parse(data, filename="demo.xlsx").errors[0].code == "formula"


@pytest.mark.parametrize(
    "name",
    [
        "../unsafe.xml",
        "/unsafe.xml",
        "xl\\unsafe.xml",
        "xl/vbaProject.bin",
        "xl/externalLinks/externalLink1.xml",
        "xl/embeddings/oleObject1.bin",
    ],
)
def test_xlsx_rejects_unsafe_or_active_archive_members(parse, name):
    data = workbook_bytes(PRODUCT_HEADER.decode().split(","))
    data = repackage_xlsx(data, extra=[(name, b"<example/>")])
    assert parse(data, filename="demo.xlsx").errors[0].code == "archive"


def test_xlsx_rejects_duplicate_archive_members(parse):
    data = workbook_bytes(PRODUCT_HEADER.decode().split(","))
    with pytest.warns(UserWarning, match="Duplicate name"):
        data = repackage_xlsx(data, extra=[("xl/workbook.xml", b"<example/>")])
    assert parse(data, filename="demo.xlsx").errors[0].code == "archive"


def test_xlsx_rejects_archive_expansion_bomb(parse):
    data = workbook_bytes(PRODUCT_HEADER.decode().split(","))
    data = repackage_xlsx(data, extra=[("xl/sharedStrings.xml", b" " * (16 * 1024 * 1024))])
    assert parse(data, filename="demo.xlsx").errors[0].code == "archive"


def test_xlsx_rejects_external_relationship(parse):
    data = workbook_bytes(PRODUCT_HEADER.decode().split(","))
    data = repackage_xlsx(
        data,
        replacements={
            "xl/_rels/workbook.xml.rels": (
                b"</Relationships>",
                b'<Relationship Id="foo" Target="https://example.test/" '
                b'TargetMode="External" Type="urn:unrelated"/></Relationships>',
            ),
        },
    )
    assert parse(data, filename="demo.xlsx").errors[0].code == "archive"


def test_xlsx_does_not_round_sub_kopeck_precision_lost_by_a_float(parse):
    data = workbook_bytes(PRODUCT_HEADER.decode().split(","), ["0001", "P", 10.25, 2, 3, ""])
    data = repackage_xlsx(
        data,
        replacements={"xl/worksheets/sheet1.xml": (b">10.25</", b">10.25000000000000001</")},
    )
    error = parse(data, filename="demo.xlsx").errors[0]
    assert (error.code, error.row_number, error.column) == ("cell_type", 2, "price_rubles")


def test_xlsx_does_not_strip_controls_from_numeric_text(parse):
    data = workbook_bytes(PRODUCT_HEADER.decode().split(","), ["0001", "P", "1\t", 2, 3, ""])
    errors = parse(data, filename="demo.xlsx").errors
    assert any(error.code == "cell_control" and error.column == "price_rubles" for error in errors)


@pytest.mark.parametrize(
    ("name", "before", "after"),
    [
        (
            "xl/workbook.xml",
            b"</workbook>",
            b"<externalReferences><externalReference/></externalReferences></workbook>",
        ),
        (
            "xl/worksheets/sheet1.xml",
            b"</worksheet>",
            b'<oleObjects><oleObject progId="Package"/></oleObjects></worksheet>',
        ),
        (
            "xl/worksheets/sheet1.xml",
            b"<worksheet ",
            b'<?xml version="1.0" encoding="nonexistent-charset"?><worksheet ',
        ),
    ],
)
def test_xlsx_rejects_unsupported_xml_even_without_external_parts(parse, name, before, after):
    data = workbook_bytes(PRODUCT_HEADER.decode().split(","), ["0001", "P", 1, 2, 3, ""])
    data = repackage_xlsx(data, replacements={name: (before, after)})

    assert parse(data, filename="demo.xlsx").errors[0].code == "archive"


@pytest.mark.parametrize("filename", ["demo.csv", "demo.xlsx"])
def test_malformed_cells_never_reach_business_row_validation(parse, filename):
    if filename.endswith("csv"):
        data = PRODUCT_HEADER + b"\nBAD\x00,P,0,1,2,Demo\n" + PRODUCT_DATA
    else:
        data = workbook_bytes(
            PRODUCT_HEADER.decode().split(","),
            [101, "P", 0, 1, 2, "Demo"],
            ["000A", "P", 10.50, 0, 2, "Demo"],
        )
    result = parse(data, filename=filename)

    assert result.row_count == 2
    assert result.errors[0].column == "seller_sku"
    assert [row.number for row in result.rows] == [3]

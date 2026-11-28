import pytest

from apps.catalog.ingestion.adapters import parse_page, validate_adapter_config
from apps.catalog.ingestion.http import IngestionError, SourcePolicy

TABLE_CONFIG = {
    "table_selector": "#catalog > table.parts",
    "columns": {"part_no": 0, "name": 1, "position": 2, "drawing": 3},
    "manufacturer_text": "Claim",
    "machine_text": "Model",
    "assembly_text": "Assembly",
    "drawing_kind": "ASSEMBLY",
    "next_selector": 'a[rel~="next"]',
}
LINKS_CONFIG = {
    "container_selector": "#catalog",
    "link_selector": "ul > li a",
    "manufacturer_text": "Claim",
    "heading_selector": "h3",
}
PDF_CONFIG = {"container_selector": "main", "link_selector": "a"}
PAGE_URL = "https://example.test/catalog/page.html"


def parse(adapter, config, html, *, max_rows=1000):
    return parse_page(
        adapter,
        config,
        html,
        PAGE_URL,
        SourcePolicy(
            allowed_hosts=["example.test"],
            allowed_path_prefixes={"example.test": ["/catalog/"]},
        ),
        max_rows=max_rows,
        check_deadline=lambda: None,
    )


def test_table_keeps_source_evidence_and_only_drawings_from_explicit_cell():
    result = parse(
        "HTML_TABLE",
        TABLE_CONFIG,
        """
        <img src="/catalog/logo.png"><base href="https://example.invalid/">
        <div id="catalog"><table class="parts">
        <thead><tr><th>Article</th><th>Name</th><th>Position</th><th>Drawing</th></tr></thead>
        <tbody>
          <tr><td>００１–А<td> Seal &nbsp;  ring<img src="photo.jpg"><td>01
          <td><a href="drawing.pdf#page=1"><img src="thumbnail.jpg"></a>
          <tr><td>００１–А<td>Seal ring<td>02<td><img src="second.png">
        </tbody></table></div>
        <a rel="next" href="?page=2">More</a>
        """,
    )

    assert not result.diagnostics
    assert result.next_url == "https://example.test/catalog/page.html?page=2"
    assert result.inspected_rows == 2
    first, second = result.parts
    assert (first.part_no, first.normalized_no, first.name) == ("００１–А", "001а", "Seal ring")
    assert (first.machine_text, first.assembly_text, first.position_text) == (
        "Model",
        "Assembly",
        "01",
    )
    assert first.evidence_locator == "table[0]/row[1]"
    assert second.position_text == "02"
    assert [(drawing.url, drawing.kind) for drawing in first.drawings] == [
        ("https://example.test/catalog/drawing.pdf", "ASSEMBLY"),
    ]
    assert [drawing.url for drawing in second.drawings] == [
        "https://example.test/catalog/second.png",
    ]


def test_table_rejects_ambiguous_cells_invalid_number_and_invalid_drawing_url():
    result = parse(
        "HTML_TABLE",
        TABLE_CONFIG,
        """
        <div id="catalog"><table class="parts">
        <tr><td rowspan="2">01</td><td>Ambiguous</td><td></td><td></td></tr>
        <tr><td>Prior row spans this row</td><td></td><td></td></tr>
        <tr><td>–</td><td>Missing normalized article</td><td></td><td></td></tr>
        <tr><td>03</td><td>Outside allowlist</td><td></td>
            <td><a href="https://example.invalid/item.pdf">Drawing</a></td></tr>
        </table></div>
        """,
    )

    assert not result.parts
    assert {item.locator for item in result.diagnostics} >= {
        "table[0]/row[0]",
        "table[0]/row[1]",
        "table[0]/row[2]",
        "table[0]/row[3]",
    }


def test_part_links_scope_content_anchored_article_and_preceding_heading():
    result = parse(
        "PART_LINKS",
        LINKS_CONFIG,
        """
        <nav><ul><li><a href="nav">Navigation (001)</a></li></ul></nav>
        <section id="catalog">
          <h3>Cooling &amp; Ventilation</h3>
          <ul><li><a href="item">Seal (001)</a>
            <li><a href="item">Unexpected (nested (002))</a>
            <li><a href="item">Trailing (003) suffix</a></ul>
          <h3>Housing</h3>
          <ul><li><a href="https://example.invalid/item">Seal (004)</a></ul>
        </section>
        """,
    )

    assert [(part.part_no, part.assembly_text) for part in result.parts] == [
        ("001", "Cooling & Ventilation"),
        ("004", "Housing"),
    ]
    assert result.parts[0].page_url == PAGE_URL
    assert result.parts[0].evidence_locator == "anchor[0] https://example.test/catalog/item"
    assert result.parts[1].evidence_locator == "anchor[3]"
    assert [item.locator for item in result.diagnostics] == ["anchor[1]", "anchor[2]"]


def test_pdf_index_only_collects_standalone_documents_and_deduplicates():
    result = parse(
        "PDF_INDEX",
        PDF_CONFIG,
        """
        <nav><a href="/catalog/nav.pdf">Outside scope</a></nav>
        <main><a href="sheet.PDF?version=4#page=1">Document</a>
        <a href="sheet.PDF?version=4">Duplicate</a>
        <a href="photo.png">Image</a><a href="more.html">Details</a></main>
        """,
    )

    assert not result.parts
    assert not result.diagnostics
    assert [(item.url, item.kind) for item in result.drawings] == [
        ("https://example.test/catalog/sheet.PDF?version=4", "CATALOG_PDF"),
    ]


def test_explicit_document_selector_can_allow_extensionless_pdf_links():
    result = parse(
        "PDF_INDEX",
        {**PDF_CONFIG, "link_selector": 'a[type="application/pdf"]'},
        '<main><a type="application/pdf" href="document?edition=1">Document</a></main>',
    )
    assert not result.diagnostics
    assert result.drawings[0].url == "https://example.test/catalog/document?edition=1"


@pytest.mark.parametrize(
    ("anchors", "code"),
    [
        (
            '<a rel="next" href="?page=2"></a><a rel="next" href="?page=3"></a>',
            "pagination_ambiguous",
        ),
        ('<a rel="next" href="page.html#next"></a>', "pagination_loop"),
        ('<a rel="next" href="https://example.invalid/catalog/"></a>', "invalid_pagination_url"),
    ],
)
def test_pagination_stops_with_diagnostic(anchors, code):
    result = parse(
        "PDF_INDEX",
        {**PDF_CONFIG, "next_selector": 'a[rel~="next"]'},
        f'<main><a href="sheet.pdf">Document</a>{anchors}</main>',
    )

    assert result.next_url is None
    assert code in {item.code for item in result.diagnostics}
    assert len(result.drawings) == 1


def test_missing_scope_is_not_a_successful_empty_import():
    result = parse("PDF_INDEX", PDF_CONFIG, '<nav><a href="sheet.pdf">Document</a></nav>')
    assert not result.drawings
    assert {item.code for item in result.diagnostics} == {"required_content_missing"}


def test_budget_counts_rejected_candidates_and_reports_truncation():
    result = parse(
        "PART_LINKS",
        LINKS_CONFIG,
        '<main id="catalog"><ul>'
        '<li><a href="item">invalid</a></li>'
        + "".join(f'<li><a href="item">Seal ({index:03d})</a></li>' for index in range(120))
        + "</ul></main>",
        max_rows=110,
    )
    assert result.inspected_rows == 110
    assert len(result.parts) == 109
    assert result.parts[0].part_no == "000"
    assert result.parts[-1].part_no == "108"
    assert "row_limit" in {item.code for item in result.diagnostics}


@pytest.mark.parametrize(
    "overrides",
    [
        {"other": "argument"},
        {"table_selector": "table:not(.layout)"},
        {"table_selector": "table > > tr"},
        {"table_selector": "x" * 257},
        {"columns": {"part_no": 0, "name": True}},
        {"columns": {"part_no": 32, "name": 0}},
        {"columns": {"part_no": 0, "name": 0}},
        {"columns": {"part_no": 0}},
        {"manufacturer_text": " "},
        {"assembly_text": ""},
        {"drawing_kind": "CAD"},
    ],
)
def test_table_config_validates_exact_schema_before_approval(overrides):
    with pytest.raises(IngestionError):
        validate_adapter_config("HTML_TABLE", {**TABLE_CONFIG, **overrides})


def test_ambiguous_rowspan_is_rejected_even_at_end_of_table():
    result = parse(
        "HTML_TABLE",
        TABLE_CONFIG,
        """
        <div id="catalog"><table class="parts">
        <tr><td rowspan="2">001</td><td>Ambiguous relation</td></tr>
        </table></div>
        """,
    )
    assert not result.parts
    assert result.diagnostics[0].code == "row_span"


def test_header_rowspan_does_not_displace_explicit_article():
    result = parse(
        "HTML_TABLE",
        TABLE_CONFIG,
        """
        <div id="catalog"><table class="parts">
        <tr><th rowspan="2">Article</th><th>Name</th></tr>
        <tr><td>Ambiguous</td><td>Field</td></tr>
        <tr><td>001</td><td>Valid</td></tr>
        </table></div>
        """,
    )
    assert result.inspected_rows == 2
    assert result.rejected_rows == 1
    assert [item.code for item in result.diagnostics] == ["row_span"]
    assert [part.part_no for part in result.parts] == ["001"]


def test_pdf_filter_and_repeats_are_not_reported_as_invalid_rows():
    result = parse(
        "PDF_INDEX",
        PDF_CONFIG,
        """
        <main><a href="sheet.pdf">Document</a>
        <a href="sheet.pdf#fragment">Duplicate</a>
        <a href="photo.jpg">Image</a>
        <a href="https://example.invalid/document.pdf">Unapproved</a></main>
        """,
    )
    assert result.rejected_rows == 1
    assert len(result.drawings) == 1
    assert [item.code for item in result.diagnostics] == ["url_scope"]

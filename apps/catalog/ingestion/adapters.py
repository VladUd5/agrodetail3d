from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urlsplit

from apps.catalog.ingestion.http import IngestionError, SourcePolicy
from apps.catalog.normalization import normalize_article

_MAX_NODES = 40_000
_MAX_DEPTH = 128
_MAX_ROW_DIAGNOSTICS = 196
_SELECTOR_LIMIT = 256
_MAX_LOCATOR = 255
_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_IGNORED = frozenset({"script", "style", "template", "noscript", "iframe"})
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_TEXT_BLOCKS = _HEADINGS | {"div", "p", "li"}
_SECTIONS = frozenset({"tbody", "thead", "tfoot"})
_CELLS = frozenset({"td", "th"})
_ARTICLE_LINK = re.compile(r"(.+?)\s*\(([^()]+)\)")
_NAME = r"[-_a-zA-Z][-_a-zA-Z0-9]*"
_TAG = re.compile(rf"{_NAME}|\*")
_CLASS_ID = re.compile(rf"([.#])({_NAME})")
_ATTRIBUTE = re.compile(
    rf"""\[({_NAME})(?:\s*(=|\$=|~=)\s*(?:"([^"\\]*)"|'([^'\\]*)'|({_NAME})))?\]"""
)
_DOCUMENT_MARKER = re.compile(r"(?:^|[-_])(?:pdf|document)(?:[-_]|$)", re.IGNORECASE)
_DRAWING_KINDS = frozenset({"ASSEMBLY", "PART_DRAWING", "CATALOG_PDF", "UNKNOWN"})
_COLUMNS = frozenset(
    {"part_no", "name", "manufacturer", "machine", "assembly", "position", "drawing"}
)
_FIXED_LENGTHS = {"manufacturer_text": 160, "machine_text": 160, "assembly_text": 160}


@dataclass(frozen=True, slots=True)
class ParsedDrawing:
    url: str
    kind: str


@dataclass(frozen=True, slots=True)
class ParsedPart:
    page_url: str
    manufacturer_text: str
    part_no: str
    normalized_no: str
    name: str
    machine_text: str
    assembly_text: str
    position_text: str
    evidence_locator: str
    drawings: tuple[ParsedDrawing, ...]


@dataclass(frozen=True, slots=True)
class ParseDiagnostic:
    code: str
    locator: str
    message: str


@dataclass(frozen=True, slots=True)
class ParseResult:
    parts: tuple[ParsedPart, ...]
    drawings: tuple[ParsedDrawing, ...]
    next_url: str | None
    diagnostics: tuple[ParseDiagnostic, ...]
    inspected_rows: int
    rejected_rows: int


@dataclass(slots=True, eq=False)
class _Node:
    tag: str
    attrs: dict[str, str]
    order: int
    content: list[_Node | str] = field(default_factory=list)

    def children(self) -> Iterator[_Node]:
        for item in self.content:
            if isinstance(item, _Node) and item.tag not in _IGNORED:
                yield item

    def text(self) -> str:
        return _collapse("".join(self._text_fragments()))

    def _text_fragments(self) -> Iterator[str]:
        for item in self.content:
            if isinstance(item, str):
                yield item
            elif item.tag in _IGNORED or item.tag == "table":
                continue
            elif item.tag in {"br", "hr"}:
                yield " "
            elif item.tag in _TEXT_BLOCKS:
                yield " "
                yield from item._text_fragments()
                yield " "
            else:
                yield from item._text_fragments()


class _TreeBuilder(HTMLParser):
    def __init__(self, check_deadline: Callable[[], None]):
        super().__init__(convert_charrefs=True)
        self.root = _Node("", {}, 0)
        self.stack = [self.root]
        self.node_count = 0
        self.events = 0
        self.check_deadline = check_deadline

    def _tick(self) -> None:
        self.events += 1
        if self.events % 256 == 0:
            self.check_deadline()

    def _close(self, tags: frozenset[str], *, boundary: frozenset[str] = frozenset()) -> None:
        for index in range(len(self.stack) - 1, 0, -1):
            node_tag = self.stack[index].tag
            if node_tag in tags:
                del self.stack[index:]
                return
            if node_tag in boundary or node_tag in _IGNORED:
                return

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._tick()
        # HTML allows omitted closing tags for common list and table structures.
        if tag in _CELLS:
            self._close(_CELLS, boundary=frozenset({"tr", "table"}))
        elif tag == "tr":
            self._close(frozenset({"tr"}), boundary=_SECTIONS | {"table"})
        elif tag in _SECTIONS:
            self._close(_SECTIONS, boundary=frozenset({"table"}))
            self._close(frozenset({"tr"}), boundary=frozenset({"table"}))
        elif tag == "li":
            self._close(frozenset({"li"}), boundary=frozenset({"ol", "ul"}))
        elif tag in _HEADINGS:
            self._close(_HEADINGS)
        elif tag in {"a", "p"}:
            self._close(frozenset({tag}))

        self.node_count += 1
        if self.node_count > _MAX_NODES or len(self.stack) > _MAX_DEPTH:
            raise IngestionError("html_structure_limit", "Превышен предел структуры HTML.")
        # HTML uses the first instance of a duplicated attribute.
        values: dict[str, str] = {}
        for name, value in attrs:
            values.setdefault(name, value or "")
        node = _Node(tag, values, self.node_count)
        self.stack[-1].content.append(node)
        if tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.stack.pop()

    def handle_endtag(self, tag: str) -> None:
        self._tick()
        if tag in _CELLS | _SECTIONS | {"tr"}:
            self._close(frozenset({tag}), boundary=frozenset({"table"}))
        else:
            self._close(frozenset({tag}))

    def handle_data(self, data: str) -> None:
        self._tick()
        self.stack[-1].content.append(data)


@dataclass(frozen=True, slots=True)
class _Attribute:
    name: str
    operator: str
    value: str

    def matches(self, attrs: dict[str, str]) -> bool:
        actual = attrs.get(self.name)
        if actual is None:
            return False
        if self.operator == "=":
            return actual == self.value
        if self.operator == "$=":
            return actual.endswith(self.value)
        if self.operator == "~=":
            return self.value in actual.split()
        return True


@dataclass(frozen=True, slots=True)
class _SelectorTerm:
    tag: str
    classes: tuple[str, ...]
    ids: tuple[str, ...]
    attrs: tuple[_Attribute, ...]
    direct: bool

    def matches(self, node: _Node) -> bool:
        if self.tag not in {"*", node.tag}:
            return False
        if self.ids and any(node.attrs.get("id") != value for value in self.ids):
            return False
        if self.classes and not set(self.classes).issubset(node.attrs.get("class", "").split()):
            return False
        return all(attr.matches(node.attrs) for attr in self.attrs)

    def indicates_document(self) -> bool:
        return any(_DOCUMENT_MARKER.search(value) for value in (*self.classes, *self.ids)) or any(
            attr.value == "application/pdf"
            or attr.name in {"data-pdf", "data-document"}
            or (attr.name.startswith("data-") and _DOCUMENT_MARKER.search(attr.value))
            for attr in self.attrs
        )


type _Selector = tuple[_SelectorTerm, ...]


def _selector_error(key: str) -> IngestionError:
    return IngestionError(
        "invalid_adapter_config",
        f"Недопустимый селектор {key}: используйте тег, ID, класс, атрибут, пробел или >.",
    )


def _compile_selector(value: object, key: str) -> _Selector:
    if not isinstance(value, str) or not value.strip() or len(value) > _SELECTOR_LIMIT:
        raise _selector_error(key)
    if any(unicodedata.category(char).startswith("C") for char in value if char not in "\t\n\r"):
        raise _selector_error(key)
    value = value.strip()
    terms: list[_SelectorTerm] = []
    offset = 0
    direct = False
    while offset < len(value):
        start = offset
        tag = _TAG.match(value, offset)
        if tag:
            offset = tag.end()
        classes: list[str] = []
        ids: list[str] = []
        attrs: list[_Attribute] = []
        while offset < len(value):
            token = _CLASS_ID.match(value, offset)
            if token:
                values = classes if token[1] == "." else ids
                values.append(token[2])
                offset = token.end()
                continue
            token = _ATTRIBUTE.match(value, offset)
            if not token:
                break
            attribute_value = next((group for group in token.groups()[2:] if group is not None), "")
            if token[2] in {"$=", "~="} and not attribute_value:
                raise _selector_error(key)
            attrs.append(_Attribute(token[1].lower(), token[2] or "", attribute_value))
            offset = token.end()
        if offset == start:
            raise _selector_error(key)
        term = _SelectorTerm(
            tag[0].lower() if tag else "*", tuple(classes), tuple(ids), tuple(attrs), direct
        )
        terms.append(term)
        if offset == len(value):
            break
        separator_start = offset
        while offset < len(value) and value[offset].isspace():
            offset += 1
        direct = offset < len(value) and value[offset] == ">"
        if direct:
            offset += 1
            while offset < len(value) and value[offset].isspace():
                offset += 1
        if offset == len(value) or offset == separator_start:
            raise _selector_error(key)
    if len(terms) > 16:
        raise _selector_error(key)
    return tuple(terms)


def _select(
    root: _Node,
    selector: _Selector,
    check_deadline: Callable[[], None],
    *,
    exclude: set[_Node] | None = None,
) -> Iterator[_Node]:
    visited = 0

    def walk(node: _Node, parent_hits: list[bool], ancestor_hits: list[bool]) -> Iterator[_Node]:
        nonlocal visited
        visited += 1
        if visited % 128 == 0:
            check_deadline()
        # Each flag says whether the selector prefix through that term matched.
        # Retaining all prefix matches avoids backtracking over ancestor combinations.
        hits = [selector[0].matches(node)]
        for index, term in enumerate(selector[1:]):
            previous = parent_hits if term.direct else ancestor_hits
            hits.append(previous[index] and term.matches(node))
        if node is not root and hits[-1]:
            yield node
        through_here = [old or hit for old, hit in zip(ancestor_hits, hits, strict=True)]
        for child in node.children():
            if exclude is None or child not in exclude:
                yield from walk(child, hits, through_here)

    no_matches = [False] * len(selector)
    yield from walk(root, no_matches, no_matches)


@dataclass(frozen=True, slots=True)
class _AdapterConfig:
    scope: _Selector
    next_page: _Selector | None
    columns: dict[str, int]
    fixed: dict[str, str]
    links: _Selector | None = None
    headings: _Selector | None = None
    drawing_kind: str = "UNKNOWN"


def _collapse(value: str) -> str:
    return " ".join(value.split())


def _safe_text(value: str, limit: int, *, required: bool) -> bool:
    return (
        len(value) <= limit
        and (bool(value) or not required)
        and all(unicodedata.category(char) not in {"Cc", "Cf", "Cs"} for char in value)
    )


def _validated_config(adapter: str, config: object) -> _AdapterConfig:
    schemas = {
        "HTML_TABLE": (
            {"table_selector", "columns"},
            {"next_selector", "drawing_kind", *_FIXED_LENGTHS},
        ),
        "PART_LINKS": (
            {"container_selector", "link_selector", "manufacturer_text"},
            {"next_selector", "heading_selector", "machine_text", "assembly_text"},
        ),
        "PDF_INDEX": ({"container_selector", "link_selector"}, {"next_selector"}),
    }
    schema = schemas.get(adapter) if isinstance(adapter, str) else None
    if schema is None:
        raise IngestionError("invalid_adapter_config", "Неизвестный адаптер HTML.")
    required, optional = schema
    if not isinstance(config, dict) or not required <= config.keys() <= required | optional:
        raise IngestionError("invalid_adapter_config", "Недопустимый набор настроек адаптера.")

    selectors = {
        key: _compile_selector(value, key)
        for key, value in config.items()
        if key.endswith("_selector")
    }
    fixed: dict[str, str] = {}
    for key, limit in _FIXED_LENGTHS.items():
        if key in config:
            raw = config[key]
            if not isinstance(raw, str) or not _safe_text(_collapse(raw), limit, required=True):
                raise IngestionError("invalid_adapter_config", f"Недопустимое значение {key}.")
            fixed[key] = _collapse(raw)

    columns: dict[str, int] = {}
    if adapter == "HTML_TABLE":
        raw_columns = config["columns"]
        if (
            not isinstance(raw_columns, dict)
            or not {"part_no", "name"} <= raw_columns.keys() <= _COLUMNS
            or any(type(index) is not int or not 0 <= index <= 31 for index in raw_columns.values())
            or len(set(raw_columns.values())) != len(raw_columns)
        ):
            raise IngestionError("invalid_adapter_config", "Недопустимая карта столбцов.")
        columns = raw_columns
        if "manufacturer" not in columns and "manufacturer_text" not in fixed:
            raise IngestionError("invalid_adapter_config", "Не настроен источник производителя.")

    kind = config.get("drawing_kind", "UNKNOWN")
    if not isinstance(kind, str) or kind not in _DRAWING_KINDS:
        raise IngestionError("invalid_adapter_config", "Неизвестный вид чертежа.")
    return _AdapterConfig(
        scope=selectors["table_selector" if adapter == "HTML_TABLE" else "container_selector"],
        next_page=selectors.get("next_selector"),
        columns=columns,
        fixed=fixed,
        links=selectors.get("link_selector"),
        headings=selectors.get("heading_selector"),
        drawing_kind=kind,
    )


def validate_adapter_config(adapter: str, config: object) -> None:
    _validated_config(adapter, config)


def _part(
    page_url: str,
    values: dict[str, str],
    locator: str,
    drawings: tuple[ParsedDrawing, ...] = (),
) -> ParsedPart:
    lengths = {"part_no": 100, "name": 255, "position_text": 64, **_FIXED_LENGTHS}
    required_fields = {"part_no", "name", "manufacturer_text"}
    for key, length in lengths.items():
        if not _safe_text(values.get(key, ""), length, required=key in required_fields):
            raise IngestionError("row_field_invalid", f"Пустое или недопустимое поле {key}.")
    normalized = normalize_article(values["part_no"])
    if not _safe_text(normalized, 200, required=True):
        raise IngestionError(
            "row_article_invalid", "Пустой или недопустимый нормализованный артикул."
        )
    return ParsedPart(
        page_url=page_url,
        manufacturer_text=values["manufacturer_text"],
        part_no=values["part_no"],
        normalized_no=normalized,
        name=values["name"],
        machine_text=values.get("machine_text", ""),
        assembly_text=values.get("assembly_text", ""),
        position_text=values.get("position_text", ""),
        evidence_locator=locator,
        drawings=drawings,
    )


def _drawing_links(cell: _Node) -> Iterator[str]:
    for node in cell.children():
        if node.tag == "a" and node.attrs.get("href"):
            yield node.attrs["href"]
        elif node.tag == "img" and node.attrs.get("src"):
            yield node.attrs["src"]
        elif node.tag != "table":
            yield from _drawing_links(node)


def _table_part(
    page_url: str,
    policy: SourcePolicy,
    config: _AdapterConfig,
    cells: list[_Node],
    locator: str,
) -> ParsedPart:
    values = dict(config.fixed)
    drawings: tuple[ParsedDrawing, ...] = ()
    for column, index in config.columns.items():
        cell = cells[index] if index < len(cells) else None
        if column == "drawing":
            if cell is not None:
                drawings = tuple(
                    dict.fromkeys(
                        ParsedDrawing(policy.validate(url, base=page_url), config.drawing_kind)
                        for url in _drawing_links(cell)
                    )
                )
            continue
        key = column if column in {"part_no", "name"} else f"{column}_text"
        value = cell.text() if cell is not None else ""
        if value or column in {"part_no", "name", "manufacturer"}:
            values[key] = value
    return _part(page_url, values, locator, drawings)


def _row_groups(table: _Node) -> Iterator[list[_Node]]:
    direct: list[_Node] = []
    for child in table.children():
        if child.tag == "tr":
            direct.append(child)
            continue
        if direct:
            yield direct
            direct = []
        if child.tag in _SECTIONS:
            yield [row for row in child.children() if row.tag == "tr"]
    if direct:
        yield direct


def _span(value: str, upper: int) -> int:
    value = value.strip()
    if not value.isascii() or not value.isdecimal() or len(value) > 5:
        return max(upper, 2)
    return int(value) or max(upper, 2)


@dataclass(slots=True)
class _Extraction:
    config: _AdapterConfig
    page_url: str
    policy: SourcePolicy
    max_rows: int
    check_deadline: Callable[[], None]
    parts: list[ParsedPart] = field(default_factory=list)
    drawings: dict[ParsedDrawing, None] = field(default_factory=dict)
    diagnostics: list[ParseDiagnostic] = field(default_factory=list)
    inspected_rows: int = 0
    rejected_rows: int = 0

    def row(self, locator: str) -> bool:
        self.check_deadline()
        if self.inspected_rows >= self.max_rows:
            self.diagnostics.append(
                ParseDiagnostic("row_limit", locator, "Достигнут предел строк или ссылок.")
            )
            return False
        self.inspected_rows += 1
        return True

    def row_error(self, locator: str, error: IngestionError) -> None:
        self.rejected_rows += 1
        if len(self.diagnostics) < _MAX_ROW_DIAGNOSTICS:
            self.diagnostics.append(ParseDiagnostic(error.code, locator, error.message))

    def table(self, scopes: list[_Node]) -> None:
        for table_index, table in enumerate(scopes):
            row_index = 0
            for rows in _row_groups(table):
                spanning_until = -1
                for group_index, row in enumerate(rows):
                    self.check_deadline()
                    locator = f"table[{table_index}]/row[{row_index}]"
                    row_index += 1
                    cells = [cell for cell in row.children() if cell.tag in _CELLS]
                    rowspan = max(
                        (
                            _span(cell.attrs.get("rowspan", "1"), len(rows) - group_index)
                            for cell in cells
                        ),
                        default=1,
                    )
                    ambiguous = (
                        spanning_until >= group_index
                        or rowspan > 1
                        or any(_span(cell.attrs.get("colspan", "1"), 32) > 1 for cell in cells)
                    )
                    spanning_until = max(spanning_until, group_index + rowspan - 1)
                    if any(cell.tag == "th" for cell in cells):
                        continue
                    if not self.row(locator):
                        return
                    if ambiguous:
                        self.row_error(
                            locator, IngestionError("row_span", "Неоднозначное объединение ячеек.")
                        )
                        continue
                    try:
                        self.parts.append(
                            _table_part(self.page_url, self.policy, self.config, cells, locator)
                        )
                    except IngestionError as error:
                        self.row_error(locator, error)

    def extract_links(self, scopes: list[_Node], *, pdf_index: bool) -> None:
        selector = self.config.links
        if selector is None:
            return
        explicit_document = selector[-1].indicates_document()
        links = self._scoped_links(scopes, selector, pdf_index=pdf_index)
        for index, (link, heading) in enumerate(links):
            locator = f"anchor[{index}]"
            href = link.attrs.get("href", "")
            if not self.row(locator):
                return
            if pdf_index:
                self._pdf(href, locator, explicit_document=explicit_document)
            else:
                self._part_link(link, href, locator, heading)

    def _scoped_links(
        self, scopes: list[_Node], selector: _Selector, *, pdf_index: bool
    ) -> list[tuple[_Node, _Node | None]]:
        all_scopes = set(scopes)
        links: list[tuple[_Node, _Node | None]] = []
        for container in scopes:
            anchors = (
                node
                for node in _select(container, selector, self.check_deadline, exclude=all_scopes)
                if node.tag == "a"
            )
            headings = self.config.headings
            preceding: _Node | None = None
            candidates = iter(
                ()
                if pdf_index or headings is None
                else _select(container, headings, self.check_deadline, exclude=all_scopes)
            )
            next_heading = next(candidates, None)
            for anchor in anchors:
                while next_heading is not None and next_heading.order < anchor.order:
                    preceding = next_heading
                    next_heading = next(candidates, None)
                links.append((anchor, preceding))
        # Nested selected containers retain their own headings and do not duplicate anchors.
        links.sort(key=lambda item: item[0].order)
        return links

    def _pdf(self, href: str, locator: str, *, explicit_document: bool) -> None:
        if not href:
            return
        try:
            pdf_extension = urlsplit(href).path.lower().endswith(".pdf")
        except ValueError:
            self.row_error(locator, IngestionError("invalid_document_url", "Недопустимая ссылка."))
            return
        if not pdf_extension and not explicit_document:
            return
        try:
            url = self.policy.validate(href, base=self.page_url)
        except IngestionError as error:
            self.row_error(locator, error)
            return
        self.drawings.setdefault(ParsedDrawing(url, "CATALOG_PDF"))

    def _part_link(self, link: _Node, href: str, locator: str, heading: _Node | None) -> None:
        match = _ARTICLE_LINK.fullmatch(link.text())
        if match is None:
            self.row_error(
                locator,
                IngestionError("link_article_pattern", "Ожидается подпись «имя (артикул)»."),
            )
            return
        values = {**self.config.fixed, "name": _collapse(match[1]), "part_no": _collapse(match[2])}
        if heading is not None and (heading_text := heading.text()):
            values["assembly_text"] = heading_text
        if href:
            try:
                target = self.policy.validate(href, base=self.page_url)
            except IngestionError:
                pass  # The optional product URL is neither stored nor fetched if outside policy.
            else:
                annotated = f"{locator} {target}"
                if len(annotated) <= _MAX_LOCATOR:
                    locator = annotated
        try:
            self.parts.append(_part(self.page_url, values, locator))
        except IngestionError as error:
            self.row_error(locator, error)

    def next_url(self, root: _Node) -> str | None:
        if self.config.next_page is None:
            return None
        urls: set[str] = set()
        for link in _select(root, self.config.next_page, self.check_deadline):
            if link.tag != "a" or not link.attrs.get("href"):
                self.diagnostics.append(
                    ParseDiagnostic(
                        "invalid_pagination_url", "next", "Настройка пагинации выбрала не ссылку."
                    )
                )
                return None
            try:
                urls.add(self.policy.validate(link.attrs["href"], base=self.page_url))
            except IngestionError:
                self.diagnostics.append(
                    ParseDiagnostic(
                        "invalid_pagination_url",
                        "next",
                        "Следующая страница вне области источника.",
                    )
                )
                return None
            if len(urls) > 1:
                self.diagnostics.append(
                    ParseDiagnostic(
                        "pagination_ambiguous", "next", "Найдено несколько следующих страниц."
                    )
                )
                return None
        target = next(iter(urls), None)
        if target == self.page_url:
            self.diagnostics.append(
                ParseDiagnostic(
                    "pagination_loop", "next", "Следующая страница совпадает с текущей."
                )
            )
            return None
        return target


def parse_page(
    adapter: str,
    config: object,
    html: str,
    page_url: str,
    policy: SourcePolicy,
    *,
    max_rows: int,
    check_deadline: Callable[[], None],
) -> ParseResult:
    parsed_config = _validated_config(adapter, config)
    page_url = policy.validate(page_url)
    parser = _TreeBuilder(check_deadline)
    try:
        for offset in range(0, len(html), 16_384):
            check_deadline()
            parser.feed(html[offset : offset + 16_384])
        parser.close()
    except (AssertionError, ValueError):
        raise IngestionError("html_invalid", "Некорректная структура HTML.") from None
    check_deadline()

    selection = _select(parser.root, parsed_config.scope, check_deadline)
    scopes = [node for node in selection if adapter != "HTML_TABLE" or node.tag == "table"]
    extraction = _Extraction(parsed_config, page_url, policy, max_rows, check_deadline)
    if not scopes:
        extraction.diagnostics.append(
            ParseDiagnostic("required_content_missing", "", "Не найден настроенный блок каталога.")
        )
        next_url = None
    else:
        if adapter == "HTML_TABLE":
            extraction.table(scopes)
        else:
            extraction.extract_links(scopes, pdf_index=adapter == "PDF_INDEX")
        if not extraction.parts and not extraction.drawings:
            extraction.diagnostics.append(
                ParseDiagnostic(
                    "no_valid_results", "", "Не найдено подходящих деталей или документов."
                )
            )
        next_url = extraction.next_url(parser.root)
    return ParseResult(
        tuple(extraction.parts),
        tuple(extraction.drawings),
        next_url,
        tuple(extraction.diagnostics),
        extraction.inspected_rows,
        extraction.rejected_rows,
    )

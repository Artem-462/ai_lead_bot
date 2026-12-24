from __future__ import annotations

import io
import json
import re
import sys
from typing import Any

import pdfplumber
import pdfplumber.utils

PDF_MAGIC_BYTES = b"%PDF-"
MAX_PDF_PAGES = 100
INVALID_PDF_EXIT_CODE = 2
_TABLE_PREFIX = "[Table Row | "

_HEADER_LABELS = frozenset({
    "key", "value", "parameter", "parameters", "name", "service", "product", "feature",
    "description", "price", "cost", "rate", "tariff", "plan", "duration", "term", "quantity",
    "qty", "unit", "status", "type", "date", "amount", "total", "code", "id", "number",
    "ключ", "значення", "значение", "параметр", "параметри", "параметры", "назва",
    "название", "найменування", "наименование", "послуга", "услуга", "товар",
    "характеристика", "опис", "описание", "ціна", "цена", "вартість", "стоимость",
    "тариф", "термін", "срок", "кількість", "количество", "одиниця", "единица",
    "статус", "тип", "дата", "сума", "сумма", "код", "номер",
})


def _cell_text(cell: Any) -> str:
    return str(cell).strip().replace("\r", " ").replace("\n", " ") if cell is not None else ""


def _header_label(cell: str) -> str:
    return re.split(r"[\(\[,]", " ".join(cell.casefold().split()), maxsplit=1)[0].strip(" :.;")


def _looks_like_table_header(row: list[str]) -> bool:
    labels = [_header_label(cell) for cell in row if cell]
    if len(labels) < 2:
        return False
    recognized = sum(label in _HEADER_LABELS for label in labels)
    return recognized >= max(2, (len(labels) + 1) // 2) and not any(
        re.search(r"\d|[$€₴£%]", label) for label in labels if label not in _HEADER_LABELS
    )


def _format_table_row(headers: list[str], row: list[Any]) -> str:
    cells: list[str] = []
    for i, cell in enumerate(row):
        col = headers[i] if i < len(headers) else f"Col_{i + 1}"
        val = _cell_text(cell)
        cells.append(f"{col}: {val}")
    return f"{_TABLE_PREFIX}{' | '.join(cells)}]"


def _serialize_table(
    table_data: list[list[Any]],
    previous_headers: list[str] | None = None,
    *,
    explicit_header: bool = False,
) -> tuple[list[str], list[str] | None]:
    rows = []
    for row in table_data:
        if row:
            values = [_cell_text(cell) for cell in row]
            if any(values):
                rows.append(values)
    if not rows:
        return [], None

    column_count = max(len(row) for row in rows)
    rows = [row + [""] * (column_count - len(row)) for row in rows]
    matching_previous = previous_headers is not None and len(previous_headers) == column_count
    repeats_header = matching_previous and [
        _header_label(cell) for cell in rows[0]
    ] == [_header_label(cell) for cell in previous_headers]

    if explicit_header or repeats_header or _looks_like_table_header(rows[0]):
        headers = [cell or f"Col_{i + 1}" for i, cell in enumerate(rows[0])]
        data_rows = rows[1:]
    elif matching_previous:
        headers = previous_headers
        data_rows = rows
    elif column_count == 2:
        lines = []
        key = "Col_1"
        for row in rows:
            key = row[0] or key
            lines.append(f"{key}: {row[1]}")
        return lines, None
    elif len(rows) > 1:
        headers = [cell or f"Col_{i + 1}" for i, cell in enumerate(rows[0])]
        data_rows = rows[1:]
    else:
        headers = [f"Col_{i + 1}" for i in range(column_count)]
        data_rows = rows

    lines = [
        _format_table_row(headers, row) for row in data_rows
        if [_header_label(cell) for cell in row] != [_header_label(cell) for cell in headers]
    ]
    return lines, headers


def _pdf_table_has_header(page: Any, table: Any) -> bool:
    rows = getattr(table, "rows", None)
    chars = getattr(page, "chars", None)
    if not isinstance(rows, list) or not rows or not isinstance(chars, list):
        return False
    bbox = getattr(rows[0], "bbox", None)
    if not isinstance(bbox, (tuple, list)) or len(bbox) != 4:
        return False
    x0, top, x1, bottom = bbox
    header_chars = [
        char for char in chars
        if char.get("text", "").strip()
        and x0 <= (char["x0"] + char["x1"]) / 2 <= x1
        and top <= (char["top"] + char["bottom"]) / 2 < bottom
    ]
    return bool(header_chars) and all(
        "bold" in char.get("fontname", "").casefold() for char in header_chars
    )


def extract_pdf_pages(file_bytes: bytes, *, max_pages: int = MAX_PDF_PAGES) -> list[tuple[int, str]]:
    pages_data: list[tuple[int, str]] = []
    last_headers: list[str] | None = None
    with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
        if len(pdf.pages) > max_pages:
            raise ValueError(f"PDF exceeds maximum allowed page count ({max_pages})")
        for idx, page in enumerate(pdf.pages):
            page_num = idx + 1
            parts: list[str] = []
            previous_headers = last_headers
            last_headers = None

            found_tables = page.find_tables() or []
            table_bboxes = [
                tbl.bbox for tbl in found_tables if getattr(tbl, "bbox", None)
            ]

            if table_bboxes:

                def not_in_table(
                    obj: dict[str, Any], bboxes: list[Any] = table_bboxes
                ) -> bool:
                    obj_bbox = pdfplumber.utils.obj_to_bbox(obj)
                    return not any(
                        pdfplumber.utils.get_bbox_overlap(obj_bbox, bbox) is not None
                        for bbox in bboxes
                    )

                filtered_page = page.filter(not_in_table)
                text = filtered_page.extract_text()
            else:
                text = page.extract_text()

            if text and text.strip():
                parts.append(text.strip())

            for table_index, tbl in enumerate(found_tables):
                table_data = tbl.extract() if hasattr(tbl, "extract") else []
                lines, last_headers = _serialize_table(
                    table_data or [],
                    previous_headers if table_index == 0 else None,
                    explicit_header=_pdf_table_has_header(page, tbl),
                )
                parts.extend(lines)

            content = "\n\n".join(parts).strip()
            if content:
                pages_data.append((page_num, content))
    return pages_data


def main() -> int:
    try:
        file_bytes = sys.stdin.buffer.read()
        if not file_bytes.startswith(PDF_MAGIC_BYTES):
            raise ValueError("Invalid PDF file header")
        pages = extract_pdf_pages(file_bytes)
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return INVALID_PDF_EXIT_CODE
    except Exception as exc:  # noqa: BLE001 - report unexpected parser failures over stderr
        sys.stderr.write(f"{type(exc).__name__}: {exc}\n")
        return 1

    payload = json.dumps(pages, ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

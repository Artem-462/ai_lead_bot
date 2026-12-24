import asyncio
import io
import json
import logging
import os
import sys
import zipfile
from collections import OrderedDict
from pathlib import Path
from typing import Any

import numpy as np
from aiohttp import ClientError as AiohttpClientError
from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph
from google.genai import errors
from httpx import TransportError

from config import EMBEDDING_DIM, EMBEDDING_MODEL

# The vector store resolves this loader lazily to avoid a circular import.
from services.db import (
    get_all_chunks_with_metadata,
    upsert_document,
)
from services.llm import client
from services.pdf_parser import (
    _HEADER_LABELS,
    _TABLE_PREFIX,
    INVALID_PDF_EXIT_CODE,
    MAX_PDF_PAGES,
    PDF_MAGIC_BYTES,
    _cell_text,
    _format_table_row,
    _header_label,
    _looks_like_table_header,
    _pdf_table_has_header,
    _serialize_table,
    extract_pdf_pages,
)
from services.vector_store import (
    VectorStore,
    default_vector_store,
)

logger = logging.getLogger(__name__)

DOCX_MAGIC_BYTES = b"PK\x03\x04"
_EMBEDDING_ATTEMPTS = 3
_EMBEDDING_RETRY_DELAY = 1.5
_MAX_DOCX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
_PARSE_TIMEOUT_SEC = 30.0
_PDF_PARSER_SCRIPT = Path(__file__).resolve().with_name("pdf_parser.py")
QUERY_EMBEDDING_CACHE_MAX_SIZE = 128
_query_embedding_cache: OrderedDict[tuple[str, int, str], np.ndarray] = OrderedDict()

__all__ = [
    "DOCX_MAGIC_BYTES",
    "INVALID_PDF_EXIT_CODE",
    "MAX_PDF_PAGES",
    "PDF_MAGIC_BYTES",
    "QUERY_EMBEDDING_CACHE_MAX_SIZE",
    "_HEADER_LABELS",
    "_TABLE_PREFIX",
    "EmbeddingError",
    "_cell_text",
    "_extract_pdf_pages_subprocess",
    "_format_table_row",
    "_header_label",
    "_looks_like_table_header",
    "_pdf_table_has_header",
    "_serialize_table",
    "chunk_pages",
    "clear_query_embedding_cache",
    "extract_docx_pages",
    "extract_pdf_pages",
    "get_all_chunks_with_metadata",
    "get_embedding",
    "get_embeddings",
    "get_query_embedding",
    "index_document",
    "search_knowledge_base",
]


def clear_query_embedding_cache() -> None:
    _query_embedding_cache.clear()
    default_vector_store.invalidate()


class EmbeddingError(RuntimeError):
    pass


def _docx_table_has_header(table: Table) -> bool:
    if not table.rows:
        return False
    if any(
        node.get(qn("w:val"), "true") not in ("0", "false", "off")
        for node in table.rows[0]._tr.xpath("./w:trPr/w:tblHeader")
    ):
        return True
    for cell in table.rows[0].cells:
        runs = [run for paragraph in cell.paragraphs for run in paragraph.runs if run.text.strip()]
        if not runs or not all(run.bold for run in runs):
            return False
    return True


async def _extract_pdf_pages_subprocess(
    file_bytes: bytes,
    *,
    timeout: float = _PARSE_TIMEOUT_SEC,
) -> list[tuple[int, str]]:
    if not file_bytes.startswith(PDF_MAGIC_BYTES):
        raise ValueError("Invalid PDF file header")

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(_PDF_PARSER_SCRIPT),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(input=file_bytes),
            timeout=timeout,
        )
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise

    if proc.returncode == INVALID_PDF_EXIT_CODE:
        detail = stderr.decode("utf-8", errors="replace").strip() or "Invalid PDF file"
        raise ValueError(detail)
    if proc.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip() or f"exit code {proc.returncode}"
        raise RuntimeError(f"PDF parser subprocess failed: {detail}")

    raw_pages = json.loads(stdout.decode("utf-8"))
    return [(int(pg), str(text)) for pg, text in raw_pages]


def extract_docx_pages(file_bytes: bytes) -> list[tuple[int, str]]:
    if not file_bytes.startswith(DOCX_MAGIC_BYTES):
        raise ValueError("Invalid DOCX file header")
    with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
        total_uncompressed = sum(info.file_size for info in zf.infolist())
    if total_uncompressed > _MAX_DOCX_UNCOMPRESSED_BYTES:
        raise ValueError("DOCX archive exceeds maximum allowed uncompressed size")

    doc = Document(io.BytesIO(file_bytes))
    pages: dict[int, list[str]] = {}
    current_page = 1
    chars_on_page = 0

    for child in doc.element.body:
        tag = child.tag.split("}")[-1] if "}" in child.tag else child.tag

        has_page_break = bool(
            child.xpath(
                './/*[local-name()="br" and @*[local-name()="type"]="page"] | '
                './/*[local-name()="lastRenderedPageBreak"]'
            )
        )
        if has_page_break and chars_on_page > 0:
            current_page += 1
            chars_on_page = 0

        element_lines: list[str] = []
        if tag == "p":
            p = Paragraph(child, doc)
            text = p.text.strip()
            if text:
                element_lines.append(text)
        elif tag == "tbl":
            table = Table(child, doc)
            lines, _ = _serialize_table(
                [[cell.text for cell in row.cells] for row in table.rows],
                explicit_header=_docx_table_has_header(table),
            )
            element_lines.extend(lines)

        for line in element_lines:
            line_len = len(line)
            if chars_on_page + line_len > 1800 and chars_on_page > 0:
                current_page += 1
                chars_on_page = 0

            pages.setdefault(current_page, []).append(line)
            chars_on_page += line_len

    return [(pg, "\n".join(lines)) for pg, lines in sorted(pages.items()) if lines]


def _split_text(text: str, size: int, overlap: int) -> list[str]:
    overlap = min(overlap, (size - 1) // 2)
    parts = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            boundary = text.rfind(" ", start + size // 2, end)
            if boundary > start:
                end = boundary
        part = text[start:end].strip()
        if part:
            parts.append(part)
        if end == len(text):
            break
        start = max(start + 1, end - overlap)
    return parts


def _split_labelled_field(field: str, size: int, overlap: int) -> list[str]:
    if len(field) <= size:
        return [field]
    label, separator, value = field.partition(": ")
    prefix = f"{label}{separator}"
    value_size = size - len(prefix)
    if not separator or value_size <= 0:
        return _split_text(field, size, overlap)
    return [f"{prefix}{part}" for part in _split_text(value, value_size, overlap)]


def _split_table_row(row: str, chunk_size: int, overlap: int) -> list[str]:
    if len(row) <= chunk_size:
        return [row]
    payload_size = chunk_size - len(_TABLE_PREFIX) - 1
    if payload_size < 5:
        return _split_text(row, chunk_size, overlap)
    fields = row[len(_TABLE_PREFIX):].removesuffix("]").split(" | ")
    anchor_size = max(1, payload_size // 3)
    anchor = fields[0]
    if len(anchor) > anchor_size:
        anchor = f"{anchor[:anchor_size - 3]}..." if anchor_size > 3 else anchor[:anchor_size]

    fragments = []
    current: list[str] = []
    for index, field in enumerate(fields):
        field_size = payload_size if index == 0 else payload_size - len(anchor) - 3
        for piece in _split_labelled_field(field, max(1, field_size), overlap):
            if len(" | ".join([*current, piece])) > payload_size:
                fragments.append(f"{_TABLE_PREFIX}{' | '.join(current)}]")
                current = []
            if not current and index > 0:
                current.append(anchor)
            current.append(piece)
    if current:
        fragments.append(f"{_TABLE_PREFIX}{' | '.join(current)}]")
    return fragments


def chunk_pages(
    pages: list[tuple[int, str]],
    chunk_size: int = 800,
    overlap: int = 150,
    overlap_size: int | None = None,
) -> list[dict[str, Any]]:
    if overlap_size is not None:
        overlap = overlap_size
    if chunk_size <= 0 or not 0 <= overlap < chunk_size:
        raise ValueError("chunk_size must be positive and overlap must be between 0 and chunk_size - 1")
    chunks: list[dict[str, Any]] = []
    chunk_index = 0

    for page_num, text in pages:
        stripped = text.strip()
        if not stripped:
            continue

        raw_lines = stripped.split("\n")
        blocks: list[str] = []
        for line in raw_lines:
            line = line.strip()
            if not line:
                continue
            if line.startswith(_TABLE_PREFIX):
                blocks.extend(_split_table_row(line, chunk_size, overlap))
            elif len(line) <= chunk_size:
                blocks.append(line)
            else:
                blocks.extend(_split_labelled_field(line, chunk_size, overlap))

        current_blocks: list[str] = []
        current_len = 0
        for block in blocks:
            block_len = len(block) + (1 if current_blocks else 0)
            if current_blocks and current_len + block_len > chunk_size:
                chunks.append(
                    {
                        "page_number": page_num,
                        "chunk_index": chunk_index,
                        "content": "\n".join(current_blocks),
                    }
                )
                chunk_index += 1

                overlap_blocks: list[str] = []
                overlap_len = 0
                for prev in reversed(current_blocks):
                    prev_len = len(prev) + (1 if overlap_blocks else 0)
                    if overlap_len + prev_len <= overlap:
                        overlap_blocks.insert(0, prev)
                        overlap_len += prev_len
                    else:
                        break

                if overlap_len + len(block) + bool(overlap_blocks) > chunk_size:
                    current_blocks = []
                    current_len = 0
                else:
                    current_blocks = overlap_blocks
                    current_len = overlap_len

            current_len += len(block) + (1 if current_blocks else 0)
            current_blocks.append(block)

        if current_blocks:
            chunks.append(
                {
                    "page_number": page_num,
                    "chunk_index": chunk_index,
                    "content": "\n".join(current_blocks),
                }
            )
            chunk_index += 1

    return chunks


async def get_embedding(text: str) -> np.ndarray:
    embeddings = await get_embeddings([text])
    return embeddings[0]


async def get_query_embedding(query: str) -> np.ndarray:
    normalized = " ".join(query.strip().split()).casefold()
    cache_key = (EMBEDDING_MODEL, EMBEDDING_DIM, normalized)
    cached = _query_embedding_cache.get(cache_key)
    if cached is not None:
        _query_embedding_cache.move_to_end(cache_key)
        return cached

    query_emb = await get_embedding(query)
    _validate_embeddings([query_emb], 1, "Query")

    _query_embedding_cache[cache_key] = query_emb
    _query_embedding_cache.move_to_end(cache_key)
    while len(_query_embedding_cache) > QUERY_EMBEDDING_CACHE_MAX_SIZE:
        _query_embedding_cache.popitem(last=False)
    return query_emb


async def _request_embeddings(batch_texts: list[str]) -> Any:
    for attempt in range(_EMBEDDING_ATTEMPTS):
        try:
            return await asyncio.wait_for(
                client.aio.models.embed_content(
                    model=EMBEDDING_MODEL,
                    contents=batch_texts,
                    config={"output_dimensionality": EMBEDDING_DIM},
                ),
                timeout=20.0,
            )
        except (errors.APIError, errors.ClientError, TimeoutError, OSError, TransportError, AiohttpClientError) as exc:
            code = getattr(exc, "code", None)
            retryable = isinstance(exc, (TimeoutError, OSError, TransportError, AiohttpClientError)) or (
                isinstance(code, int) and (code in (408, 429) or 500 <= code < 600)
            )
            if not retryable or attempt == _EMBEDDING_ATTEMPTS - 1:
                logger.error("Embedding request failed: model=%s, attempt=%d: %s", EMBEDDING_MODEL, attempt + 1, exc)
                raise EmbeddingError(f"Embedding request failed for {EMBEDDING_MODEL}: {exc}") from exc
            delay = _EMBEDDING_RETRY_DELAY * 2 ** attempt
            logger.warning(
                "Embedding request failed: model=%s, attempt=%d/%d; retrying the same model in %.1fs: %s",
                EMBEDDING_MODEL, attempt + 1, _EMBEDDING_ATTEMPTS, delay, exc,
            )
            await asyncio.sleep(delay)


def _validate_embeddings(embeddings: list[np.ndarray], expected_count: int, context: str) -> None:
    if len(embeddings) != expected_count:
        message = (
            f"{context}: embedding count mismatch for {EMBEDDING_MODEL}: "
            f"expected {expected_count}, got {len(embeddings)}"
        )
        logger.error(message)
        raise EmbeddingError(message)
    for index, vector in enumerate(embeddings):
        if vector.ndim != 1 or vector.size != EMBEDDING_DIM:
            message = (
                f"{context}: embedding dimension mismatch for {EMBEDDING_MODEL}, vector {index}: "
                f"expected ({EMBEDDING_DIM},), got {vector.shape}"
            )
            logger.error(message)
            raise EmbeddingError(message)
        if not np.isfinite(vector).all():
            message = f"{context}: non-finite embedding values for {EMBEDDING_MODEL}, vector {index}"
            logger.error(message)
            raise EmbeddingError(message)


async def get_embeddings(texts: list[str], batch_size: int = 32) -> list[np.ndarray]:
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    if not texts:
        return []

    results: list[np.ndarray] = []
    for i in range(0, len(texts), batch_size):
        batch_texts = texts[i : i + batch_size]
        res = await _request_embeddings(batch_texts)
        raw_embeddings = getattr(res, "embeddings", None)
        if raw_embeddings is None:
            embedding = getattr(res, "embedding", None)
            raw_embeddings = [embedding] if embedding is not None else []
        try:
            batch_embeddings = [np.asarray(embedding.values, dtype=np.float32) for embedding in raw_embeddings]
        except (AttributeError, TypeError, ValueError) as exc:
            logger.error("Invalid embedding response: model=%s, batch offset=%d: %s", EMBEDDING_MODEL, i, exc)
            raise EmbeddingError(f"Invalid embedding response for {EMBEDDING_MODEL}, batch offset {i}") from exc
        _validate_embeddings(batch_embeddings, len(batch_texts), f"Batch offset {i}")
        results.extend(batch_embeddings)

    return results


async def index_document(filename: str, file_bytes: bytes) -> dict[str, Any]:
    ext = os.path.splitext(filename)[1].lower()
    if ext == ".pdf":
        file_type = "pdf"
        if not file_bytes.startswith(PDF_MAGIC_BYTES):
            raise ValueError(f"Invalid PDF file header: {filename}")
        pages = await _extract_pdf_pages_subprocess(file_bytes, timeout=_PARSE_TIMEOUT_SEC)
    elif ext == ".docx":
        file_type = "docx"
        if not file_bytes.startswith(DOCX_MAGIC_BYTES):
            raise ValueError(f"Invalid DOCX file header: {filename}")
        pages = await asyncio.wait_for(
            asyncio.to_thread(extract_docx_pages, file_bytes),
            timeout=_PARSE_TIMEOUT_SEC,
        )
    else:
        raise ValueError(f"Unsupported file extension: {ext}")

    if not pages:
        raise ValueError(f"No text extracted from document: {filename}")

    chunks = await asyncio.to_thread(chunk_pages, pages)
    if not chunks:
        raise ValueError(f"No chunks produced from document: {filename}")

    texts = [c["content"] for c in chunks]
    embeddings = await get_embeddings(texts)
    _validate_embeddings(embeddings, len(chunks), f"Document {filename}")
    for c, emb in zip(chunks, embeddings, strict=True):
        c["embedding"] = emb

    return await upsert_document(
        filename, file_type, chunks,
        embedding_model=EMBEDDING_MODEL,
        embedding_dim=int(embeddings[0].size),
    )


async def search_knowledge_base(
    query: str,
    top_k: int = 4,
    min_score: float = 0.52,
    *,
    vector_store: VectorStore | None = None,
) -> list[dict[str, Any]]:
    store = vector_store or default_vector_store
    if hasattr(store, "ensure_loaded"):
        await store.ensure_loaded()
    if getattr(store, "is_empty", False):
        return []

    query_emb = await get_query_embedding(query)
    q_norm = np.linalg.norm(query_emb)
    if q_norm == 0:
        return []

    return await store.search(
        query_vector=query_emb,
        top_k=top_k,
        min_score=min_score,
        score_window=0.08,
    )

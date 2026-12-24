import asyncio
import os
import sys
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import numpy as np
from alembic.config import Config
from sqlalchemy import Connection, case, delete, event, func, or_, select, text, update
from sqlalchemy.dialects.sqlite import Insert, insert
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import config
from alembic import command
from services.models import (
    DailyUsage,
    Document,
    DocumentChunk,
    History,
    Lead,
    User,
    utc_now,
)
from services.vector_store import invalidate_vector_store_cache

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_FILE = os.path.join(DATA_DIR, "chat_history.db")


def get_database_url() -> URL:
    database = DB_FILE if DB_FILE == ":memory:" else os.path.abspath(DB_FILE)
    return URL.create("sqlite+aiosqlite", database=database)


def create_db_engine(url: str | URL) -> AsyncEngine:
    url = make_url(url)
    engine_kwargs: dict[str, Any] = {
        "connect_args": {"timeout": 10.0} if url.get_backend_name() == "sqlite" else {},
    }
    if url.database == ":memory:":
        engine_kwargs["poolclass"] = StaticPool
    engine = create_async_engine(url, **engine_kwargs)
    if url.get_backend_name() == "sqlite":

        @event.listens_for(engine.sync_engine, "connect")
        def configure_sqlite(connection: Any, _: Any) -> None:
            cursor = connection.cursor()
            try:
                cursor.execute("PRAGMA synchronous=NORMAL")
                cursor.execute("PRAGMA foreign_keys=ON")
            finally:
                cursor.close()
    return engine


engine = create_db_engine(get_database_url())
async_session = async_sessionmaker(engine, expire_on_commit=False)


def invalidate_chunks_cache() -> None:
    rag_module = sys.modules.get("services.rag")
    clear_cache = getattr(rag_module, "clear_query_embedding_cache", None)
    if callable(clear_cache):
        clear_cache()
    invalidate_vector_store_cache()


def _run_migrations(connection: Connection) -> None:
    config = Config(os.path.join(BASE_DIR, "alembic.ini"))
    config.attributes["connection"] = connection
    config.attributes["configure_logger"] = False
    command.upgrade(config, "head")


async def init_db() -> None:
    global engine, async_session
    url = get_database_url()
    if url.database != ":memory:":
        os.makedirs(os.path.dirname(url.database), exist_ok=True)
    if engine.url != url:
        await engine.dispose()
        engine = create_db_engine(url)
        async_session = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.connect() as connection:
        if url.get_backend_name() == "sqlite" and url.database != ":memory:":
            await connection.execute(text("PRAGMA journal_mode=WAL"))
            await connection.commit()
        await connection.run_sync(_run_migrations)
    invalidate_chunks_cache()


def _user_upsert(user_id: int, username: str | None, language: str | None = None) -> Insert:
    now = utc_now()
    changes: dict[str, Any] = {"last_active": now}
    if username is not None:
        changes["username"] = username
    if language is not None:
        changes["language"] = language
    return (
        insert(User)
        .values(
            user_id=user_id,
            username=username,
            language=language or "uk",
            first_seen=now,
            last_active=now,
        )
        .on_conflict_do_update(index_elements=[User.user_id], set_=changes)
    )


async def upsert_user(user_id: int, username: str | None = None, language: str | None = None) -> None:
    async with async_session.begin() as session:
        await session.execute(_user_upsert(user_id, username, language))


async def log_dialog(
    user_id: int, username: str | None, user_message: str, bot_response: str
) -> None:
    now = utc_now()
    day_utc = now.strftime("%Y-%m-%d")
    usage_upsert = (
        insert(DailyUsage)
        .values(user_id=user_id, day_utc=day_utc, count=1)
        .on_conflict_do_update(
            index_elements=[DailyUsage.user_id, DailyUsage.day_utc],
            set_={"count": DailyUsage.count + 1},
        )
    )
    async with async_session.begin() as session:
        await session.execute(_user_upsert(user_id, username))
        await session.execute(usage_upsert)
        session.add_all(
            [
                History(user_id=user_id, role="user", content=user_message, timestamp=now),
                History(user_id=user_id, role="assistant", content=bot_response, timestamp=now),
            ]
        )


async def clear_user_history(user_id: int) -> int:
    async with async_session.begin() as session:
        result = await session.execute(delete(History).where(History.user_id == user_id))
    return int(result.rowcount or 0)


async def get_dialog_stats() -> dict[str, int]:
    today_start = utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
    today = History.timestamp >= today_start
    statement = select(
        func.count(History.id),
        func.count(func.distinct(History.user_id)),
        func.coalesce(func.sum(case((today, 1), else_=0)), 0),
    ).where(History.role == "user")
    async with async_session() as session:
        total, users, today_count = (await session.execute(statement)).one()
    return {"total": int(total), "users": int(users), "today": int(today_count)}


get_stats = get_dialog_stats


async def set_user_language(user_id: int, language: str) -> None:
    await upsert_user(user_id, language=language)


async def get_user_language(user_id: int) -> str | None:
    async with async_session() as session:
        return await session.scalar(select(User.language).where(User.user_id == user_id))


def _embedding_bytes(embedding: Any) -> bytes:
    if isinstance(embedding, (np.ndarray, list, tuple)):
        vector = np.asarray(embedding, dtype=np.float32)
    else:
        vector = np.frombuffer(bytes(embedding), dtype=np.float32)
    if vector.ndim != 1 or vector.size == 0 or not np.isfinite(vector).all():
        raise ValueError("Embedding must be a non-empty, finite, one-dimensional vector")
    return vector.tobytes()


async def upsert_document(
    filename: str,
    file_type: str,
    chunks: list[dict[str, Any]],
    *,
    embedding_model: str = config.EMBEDDING_MODEL,
    embedding_dim: int | None = None,
) -> dict[str, Any]:
    filename = filename.strip()
    embedding_model = embedding_model.strip()
    if not embedding_model:
        raise ValueError("Embedding model must be non-empty")
    serialized_embeddings = [_embedding_bytes(chunk["embedding"]) for chunk in chunks]
    item_size = np.dtype(np.float32).itemsize
    if embedding_dim is None:
        embedding_dim = (
            len(serialized_embeddings[0]) // item_size if serialized_embeddings else config.EMBEDDING_DIM
        )
    if embedding_dim <= 0:
        raise ValueError("Embedding dimension must be positive")
    for index, embedding in enumerate(serialized_embeddings):
        actual_dim = len(embedding) // item_size
        if actual_dim != embedding_dim:
            raise ValueError(
                f"Embedding dimension mismatch for {filename}, chunk {index}: "
                f"expected {embedding_dim}, got {actual_dim}"
            )
    async with async_session.begin() as session:
        doc_id = await session.scalar(
            select(Document.id).where(Document.filename.collate("NOCASE") == filename)
        )
        if doc_id is not None:
            await session.execute(delete(Document).where(Document.id == doc_id))
        document = Document(
            filename=filename,
            file_type=file_type,
            chunk_count=len(chunks),
            embedding_model=embedding_model,
            embedding_dim=embedding_dim,
        )
        session.add(document)
        await session.flush()
        session.add_all(
            [
                DocumentChunk(
                    doc_id=document.id,
                    page_number=chunk["page_number"],
                    chunk_index=chunk["chunk_index"],
                    content=chunk["content"],
                    embedding=embedding,
                )
                for chunk, embedding in zip(chunks, serialized_embeddings, strict=True)
            ]
        )
    invalidate_chunks_cache()
    return {"is_replaced": doc_id is not None, "chunk_count": len(chunks)}


async def delete_document_by_name(filename: str) -> bool:
    async with async_session.begin() as session:
        result = await session.execute(
            delete(Document).where(Document.filename.collate("NOCASE") == filename.strip())
        )
    if result.rowcount:
        invalidate_chunks_cache()
    return bool(result.rowcount)


async def delete_document_by_id(doc_id: int) -> bool:
    async with async_session.begin() as session:
        result = await session.execute(delete(Document).where(Document.id == doc_id))
    if result.rowcount:
        invalidate_chunks_cache()
    return bool(result.rowcount)


async def delete_document(filename: str | int) -> bool:
    if isinstance(filename, int):
        return await delete_document_by_id(filename)
    return await delete_document_by_name(filename)


async def clear_all_documents() -> int:
    async with async_session.begin() as session:
        result = await session.execute(delete(Document))
    invalidate_chunks_cache()
    return result.rowcount


async def list_documents() -> list[dict[str, Any]]:
    async with async_session() as session:
        documents = await session.scalars(select(Document).order_by(Document.id.desc()))
        return [
            {
                "id": document.id,
                "filename": document.filename,
                "file_type": document.file_type,
                "chunk_count": document.chunk_count,
                "uploaded_at": str(document.uploaded_at),
            }
            for document in documents
        ]


async def has_documents() -> bool:
    async with async_session() as session:
        return await session.scalar(select(Document.id).limit(1)) is not None


async def get_all_chunks_with_metadata() -> list[dict[str, Any]]:
    statement = (
        select(
            DocumentChunk.content,
            DocumentChunk.page_number,
            DocumentChunk.chunk_index,
            DocumentChunk.embedding,
            Document.filename,
            Document.embedding_model,
            Document.embedding_dim,
        )
        .join(Document, DocumentChunk.doc_id == Document.id)
        .order_by(DocumentChunk.doc_id, DocumentChunk.chunk_index)
    )
    async with async_session() as session:
        rows = (await session.execute(statement)).all()
    return [
        {
            "content": row.content,
            "page_number": row.page_number,
            "chunk_index": row.chunk_index,
            "embedding": np.frombuffer(row.embedding, dtype=np.float32),
            "filename": row.filename,
            "embedding_model": row.embedding_model,
            "embedding_dim": row.embedding_dim,
        }
        for row in rows
    ]


get_all_chunks = get_all_chunks_with_metadata


async def create_lead(
    user_id: int,
    name: str,
    phone: str,
    request_text: str,
    username: str | None = None,
    lead_uuid: str | None = None,
) -> Lead:
    lead_uuid = lead_uuid or str(uuid4())
    statement = (
        insert(Lead)
        .values(
            lead_uuid=lead_uuid,
            user_id=user_id,
            username=username,
            name=name,
            phone=phone,
            request_text=request_text,
        )
        .on_conflict_do_nothing(index_elements=[Lead.lead_uuid])
    )
    async with async_session.begin() as session:
        await session.execute(statement)
        lead = (await session.scalars(select(Lead).where(Lead.lead_uuid == lead_uuid))).one()
    return lead


async def _mark_lead_sent_impl(lead_id: int) -> None:
    statement = (
        update(Lead)
        .where(Lead.id == lead_id, Lead.status != "sent")
        .values(status="sent", attempts=Lead.attempts + 1, last_error=None, sent_at=utc_now())
    )
    async with async_session.begin() as session:
        await session.execute(statement)


async def mark_lead_sent(lead_id: int) -> None:
    await asyncio.shield(_mark_lead_sent_impl(lead_id))


async def _mark_lead_failed_impl(lead_id: int, error: str) -> None:
    statement = (
        update(Lead)
        .where(Lead.id == lead_id, Lead.status != "sent")
        .values(status="failed", attempts=Lead.attempts + 1, last_error=error, sent_at=None)
    )
    async with async_session.begin() as session:
        await session.execute(statement)


async def mark_lead_failed(lead_id: int, error: str) -> None:
    await asyncio.shield(_mark_lead_failed_impl(lead_id, error))


def _pending_leads_condition(pending_older_than_sec: float | None = None) -> Any:
    if pending_older_than_sec is None:
        return Lead.status.in_(("pending", "failed"))
    cutoff = utc_now() - timedelta(seconds=pending_older_than_sec)
    return or_(
        Lead.status == "failed",
        (Lead.status == "pending") & (Lead.created_at <= cutoff),
    )


async def get_pending_leads(
    limit: int | None = 20,
    *,
    max_attempts: int | None = None,
    pending_older_than_sec: float | None = None,
) -> list[Lead]:
    if limit is not None and limit <= 0:
        return []
    statement = select(Lead).where(_pending_leads_condition(pending_older_than_sec))
    if max_attempts is not None:
        statement = statement.where(Lead.attempts < max_attempts)
    statement = statement.order_by(Lead.created_at, Lead.id)
    if limit is not None:
        statement = statement.limit(limit)
    async with async_session() as session:
        return list(await session.scalars(statement))


async def count_pending_leads(
    *,
    max_attempts: int | None = None,
    pending_older_than_sec: float | None = None,
) -> int:
    statement = select(func.count(Lead.id)).where(_pending_leads_condition(pending_older_than_sec))
    if max_attempts is not None:
        statement = statement.where(Lead.attempts < max_attempts)
    async with async_session() as session:
        return int((await session.scalar(statement)) or 0)


async def get_failed_leads(limit: int | None = None, max_attempts: int | None = None) -> list[Lead]:
    if limit is not None and limit <= 0:
        return []
    statement = select(Lead).where(Lead.status == "failed")
    if max_attempts is not None:
        statement = statement.where(Lead.attempts < max_attempts)
    statement = statement.order_by(Lead.created_at, Lead.id)
    if limit is not None:
        statement = statement.limit(limit)
    async with async_session() as session:
        return list(await session.scalars(statement))


async def count_failed_leads(max_attempts: int | None = None) -> int:
    statement = select(func.count(Lead.id)).where(Lead.status == "failed")
    if max_attempts is not None:
        statement = statement.where(Lead.attempts < max_attempts)
    async with async_session() as session:
        return int((await session.scalar(statement)) or 0)


async def get_user_lead_rate_status(
    user_id: int,
    *,
    window_hours: int = 24,
    exclude_lead_uuid: str | None = None,
) -> tuple[int, datetime | None]:
    cutoff = utc_now() - timedelta(hours=window_hours)
    statement = select(func.count(Lead.id), func.max(Lead.created_at)).where(
        Lead.user_id == user_id,
        Lead.created_at >= cutoff,
    )
    if exclude_lead_uuid is not None:
        statement = statement.where(Lead.lead_uuid != exclude_lead_uuid)
    async with async_session() as session:
        count, last_created_at = (await session.execute(statement)).one()
    return int(count or 0), last_created_at


async def count_user_messages_today(user_id: int) -> int:
    day_utc = utc_now().strftime("%Y-%m-%d")
    statement = select(DailyUsage.count).where(
        DailyUsage.user_id == user_id,
        DailyUsage.day_utc == day_utc,
    )
    async with async_session() as session:
        return int((await session.scalar(statement)) or 0)

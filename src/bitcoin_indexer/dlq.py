from contextlib import contextmanager
from json import JSONDecodeError

import asyncio
from datetime import datetime, UTC
from pathlib import Path

import asyncpg
import httpx
import orjson
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

import db
from logger import logger
from exceptions import RpcHTTPStatusError, BitcoinRpcError


queue: asyncio.Queue[dict] = asyncio.Queue()
DLQ_FILE = Path(__file__).resolve().parents[2] / "var" / "dlq.jsonl"


@contextmanager
def add_to_deadletterqueue(height: int):
    """
    When db insertion fail (even after retries for retryable exceptions)
    add to a Dead Letter Queue the block
    """
    try:
        yield
    except (SQLAlchemyError, OSError, asyncpg.PostgresError, asyncpg.InterfaceError) as e:
        orig = getattr(e, "orig", e)  # asyncpg exception, if any
        pgcode = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
        logger.error("Block %s insertion failed [%s]: %s", height, pgcode, e)
        entry = {
            "height": height,
            "exception_type": type(e).__name__,
            "exception_pgcode": pgcode,
            "exception_message": str(e),
        }
        try:
            queue.put_nowait(entry)
        except asyncio.QueueShutDown:
            _store_to_file([entry])
    except (
        RpcHTTPStatusError,
        BitcoinRpcError,
        httpx.RequestError,
        httpx.HTTPError,
        httpx.InvalidURL,
        JSONDecodeError,
    ) as e:
        attempts = getattr(e, "attempts", None)
        if attempts:
            logger.error("%s (after %d attempt(s))", e, attempts)
        else:
            logger.error("%s", e)
        entry = {
            "height": height,
            "exception_type": type(e).__name__,
            "exception_pgcode": None,
            "exception_message": str(e),
        }
        try:
            queue.put_nowait(entry)
        except asyncio.QueueShutDown:
            _store_to_file([entry])
    except (TypeError, KeyError, ValueError, OverflowError) as e:
        logger.error("%s", e)
        entry = {
            "height": height,
            "exception_type": type(e).__name__,
            "exception_pgcode": None,
            "exception_message": str(e),
        }
        try:
            queue.put_nowait(entry)
        except asyncio.QueueShutDown:
            _store_to_file([entry])


async def dlq_writer(engine: AsyncEngine):
    """Drain the queue in batch; fallback to a local file if the DB is down"""
    while True:
        try:
            batch = [await queue.get()]
        except asyncio.QueueShutDown:
            return
        while not queue.empty():
            batch.append(queue.get_nowait())
        try:
            await db.insert_dlq(batch, engine)
        except Exception:
            _store_to_file(batch)


def _store_to_file(batch: list[dict]):
    """Fallback when the DB is unreachable: append the DLQ entries as JSON lines"""
    failed_at = datetime.now(UTC).isoformat()
    try:
        DLQ_FILE.parent.mkdir(parents=True, exist_ok=True)
        with DLQ_FILE.open("ab") as f:
            for entry in batch:
                f.write(orjson.dumps({**entry, "failed_at": failed_at}) + b"\n")
        logger.warning("Stored %s block(s) to %s.", len(batch), DLQ_FILE)
    except OSError:
        logger.exception("Could not store DLQ entries, heights lost: %s", [e["height"] for e in batch])

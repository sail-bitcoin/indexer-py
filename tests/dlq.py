from json import JSONDecodeError
from unittest.mock import AsyncMock, patch

import asyncpg
import httpx
import orjson
import pytest
from asyncio import wait_for
from sqlalchemy.exc import DBAPIError, IntegrityError, TimeoutError as SATimeoutError
from sqlalchemy.ext.asyncio import AsyncEngine

import dlq
from exceptions import RpcHTTPStatusError, BitcoinRpcError
from tests.conftest import make_dlq_entry, queued_heights

H = 999


def with_pgcode(exc: Exception, pgcode: str) -> Exception:
    """Mimic SQLAlchemy's asyncpg adapter, which copies the SQLSTATE onto the wrapped error as `pgcode`"""
    exc.pgcode = pgcode  # type: ignore[attr-defined]
    return exc


db_errors = [
    DBAPIError("INSERT ...", {}, Exception("connection is closed"), connection_invalidated=True),
    IntegrityError("INSERT ...", {}, Exception("duplicate key")),
    SATimeoutError("pool exhausted"),
    ConnectionRefusedError(),
    asyncpg.CannotConnectNowError("the database system is starting up"),
    asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation"),
    asyncpg.InterfaceError("connection is closed"),
]

rpc_errors = [
    httpx.ConnectError("connection refused"),
    httpx.ReadTimeout("timed out"),
    httpx.InvalidURL("bad url"),
    RpcHTTPStatusError(429, "Too Many Requests", "getblockhash", ["0xab"]),
    BitcoinRpcError("getblockhash", ["0xab"], -8, "invalid parameter"),
    JSONDecodeError("Expecting value", "", 0),
]

runtime_errors = [
    KeyError("coinbase_tx"),
    TypeError("error"),
    ValueError("error"),
    OverflowError("error"),
]


def ids(e):
    return type(e).__name__


@pytest.mark.parametrize("exc", db_errors + rpc_errors + runtime_errors, ids=ids)
def test__add_to_queue_on_handled_exception(exc, clear_dlq):
    with dlq.add_to_deadletterqueue(H):
        raise exc
    assert queued_heights(dlq.queue) == [H]


def test__dlq_stays_empty_if_no_exception(clear_dlq):
    with dlq.add_to_deadletterqueue(H):
        pass
    assert queued_heights(dlq.queue) == []


def test__unexpected_exception_propagates_and_is_not_queued(clear_dlq):
    with pytest.raises(RuntimeError):
        with dlq.add_to_deadletterqueue(H):
            raise RuntimeError("bug")
    assert queued_heights(dlq.queue) == []


# --------------------
# db errors
# --------------------
@pytest.mark.parametrize(
    ("exc", "pgcode"),
    [
        (IntegrityError("INSERT ...", {}, with_pgcode(Exception("duplicate key"), "23505")), "23505"),
        (asyncpg.CannotConnectNowError("the database system is starting up"), "57P03"),
        (ConnectionRefusedError(), None),
    ],
    ids=["wrapped_asyncpg", "raw_asyncpg", "oserror"],
)
def test__db_errors_queue_entry_with_pgcode(exc, pgcode, clear_dlq):
    with dlq.add_to_deadletterqueue(H):
        raise exc
    assert clear_dlq.get_nowait() == make_dlq_entry(H, pgcode, exc)


# --------------------
# rpc errors
# --------------------
@pytest.mark.parametrize("exc", rpc_errors + runtime_errors, ids=ids)
def test__non_db_errors_queue_entry_without_pgcode(exc, clear_dlq):
    with dlq.add_to_deadletterqueue(H):
        raise exc
    assert clear_dlq.get_nowait() == make_dlq_entry(H, exc=exc)


def test__rpc_errors_log_retry_attempts(clear_dlq, caplog):
    exc = RpcHTTPStatusError(429, "Too Many Requests", "getblock", ["0xab"])
    exc.attempts = 3  # type: ignore[attr-defined]  # set by utils.raise_outside_of_retry
    with dlq.add_to_deadletterqueue(H):
        raise exc
    assert caplog.messages[-1].endswith("(after 3 attempt(s))")


# --------------------
# dlq_writer
# --------------------
@patch("db.insert_dlq")
async def test_dlq_writer_is_draining_the_queue(mock_insert_dlq, clear_dlq):
    entries = [make_dlq_entry(h) for h in (1, 2, 3)]
    for entry in entries:
        dlq.queue.put_nowait(entry)
    dlq.queue.shutdown()
    assert dlq.queue.qsize() == 3

    engine = AsyncMock(spec=AsyncEngine)
    await wait_for(dlq.dlq_writer(engine), timeout=1)

    mock_insert_dlq.assert_awaited_once_with(entries, engine)
    assert dlq.queue.empty()


@patch("db.insert_dlq")
@patch("dlq._store_to_file")
async def test_dlq_writer_failover__store_in_file(mock__store_to_file, mock_insert_dlq, clear_dlq):
    entries = [make_dlq_entry(h) for h in (1, 2, 3)]
    for entry in entries:
        dlq.queue.put_nowait(entry)
    dlq.queue.shutdown()

    engine = AsyncMock(spec=AsyncEngine)
    mock_insert_dlq.side_effect = asyncpg.InvalidPasswordError("error")
    await wait_for(dlq.dlq_writer(engine), timeout=1)

    mock__store_to_file.assert_called_once_with(entries)
    assert dlq.queue.empty()


def test__sort_in_file_works(clear_dlq):
    entries = [make_dlq_entry(h) for h in (1, 2, 3)]
    dlq._store_to_file(entries)

    lines = dlq.DLQ_FILE.read_bytes().splitlines()
    stored = [orjson.loads(line) for line in lines]
    assert [{k: v for k, v in s.items() if k != "failed_at"} for s in stored] == entries
    assert all(s["failed_at"] for s in stored)

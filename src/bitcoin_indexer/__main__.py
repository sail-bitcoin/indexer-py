import asyncio
import os
import sys
from pathlib import Path
from dotenv import load_dotenv

import uvloop
from sqlalchemy.ext.asyncio import AsyncEngine

import db
import dlq
from logger import setup_logging
from semaphore_controller import SemaphoreController

# Recording wall clock and cpu time for the execution
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "benchmark"))
from cpu_io import Recorder  # pylint: disable=wrong-import-position

setup_logging(__name__)

START_HEIGHT = 878031
N_BLOCKS = 100

SEMAPHORE_INITIAL = 4
SEMPAHORE_INCREASE = 30
MAX_CONN = SEMAPHORE_INITIAL + SEMPAHORE_INCREASE
MAX_CONN_KEEPALIVE = MAX_CONN


async def process_block(
    sc: SemaphoreController, height: int, engine: AsyncEngine, db_semaphore: asyncio.Semaphore
):
    block_hash = None
    block = None
    with dlq.add_to_deadletterqueue(height):
        block_hash = await sc.get_block_hash(height)

        async with sc.getblock_semaphore:
            if block_hash is not None:
                block = await sc.get_block(block_hash)

        if block is not None:
            async with db_semaphore:
                await db.insert_block(block, engine)


async def main():
    load_dotenv()
    rec_prefix = os.getenv("RECORDER_PREFIX")
    rec = None
    if rec_prefix is not None:
        rec = Recorder(strategy=rec_prefix, n_blocks=N_BLOCKS)
    e = await db.set_up_db()
    sc = SemaphoreController(N_BLOCKS, SEMAPHORE_INITIAL, SEMPAHORE_INCREASE, MAX_CONN, MAX_CONN_KEEPALIVE)
    db_semaphore = asyncio.Semaphore(db.SA_POOL_SIZE)

    dlq_writer = asyncio.create_task(dlq.dlq_writer(e))
    try:
        async with sc:
            await asyncio.gather(
                *[process_block(sc, h, e, db_semaphore) for h in range(START_HEIGHT, START_HEIGHT + N_BLOCKS)]
            )
        await db.add_foreign_keys(e)
    finally:
        dlq.queue.shutdown()
        await dlq_writer
        await e.dispose()

    if rec is not None:
        path = rec.save()
        print(f"Saved benchmark to {path}")


if __name__ == "__main__":
    # import yappi
    # from datetime import timezone, datetime
    #
    # yappi.set_clock_type("cpu")
    # yappi.start(builtins=True)
    asyncio.run(main(), loop_factory=uvloop.new_event_loop)
    # yappi.stop()
    #
    # profile_dir = Path("./var/profiles")
    # profile_dir.mkdir(parents=True, exist_ok=True)
    # timestamp = datetime.now(timezone.utc).strftime("%Y_%m_%d_T%H%M%SZ")
    # prof_path = profile_dir / f"cpu_profile_{timestamp}.prof"
    # txt_path = profile_dir / f"cpu_profile_{timestamp}.txt"
    #
    # stats = yappi.get_func_stats()
    # stats.sort("tsub", "desc")  # self CPU time, excluding time spent in calls
    # stats.save(str(prof_path), type="pstat")  # keep full paths for the .prof (e.g. loading via pstats)
    # stats.strip_dirs()  # .txt only: drop venv path noise so names fit the "name" column
    # with open(txt_path, "w") as f:
    #     stats.print_all(
    #         out=f,
    #         limit=200,
    #         columns={
    #             0: ("name", 100),
    #             1: ("ncall", 18),
    #             2: ("tsub", 10),
    #             3: ("ttot", 10),
    #             4: ("tavg", 10),
    #         },
    #     )
    #
    # print(f"Saved profiler results to {prof_path}/.txt")

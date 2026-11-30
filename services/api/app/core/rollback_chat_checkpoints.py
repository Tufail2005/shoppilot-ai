"""Remove Phase 10 execution checkpoints after draining all chat writers."""

import argparse
import asyncio
import os

from psycopg import AsyncConnection

from app.repositories.checkpoints import purge_v2_batch


async def purge(dsn: str) -> int:
    total = 0
    async with await AsyncConnection.connect(dsn, autocommit=True, connect_timeout=5) as conn:
        await conn.execute("SET statement_timeout = '5s'")
        await conn.execute("SET lock_timeout = '1s'")
        row = await (await conn.execute("SELECT current_user")).fetchone()
        if row != ("shoppilot_api",):
            raise RuntimeError("Rollback requires the restricted shoppilot_api role")
        while count := await purge_v2_batch(conn):
            total += count
    return total


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--writers-drained", action="store_true", required=True)
    parser.parse_args()
    dsn = os.environ.get("CHAT_CHECKPOINT_ROLLBACK_DSN")
    if not dsn:
        parser.error("Set CHAT_CHECKPOINT_ROLLBACK_DSN to the explicitly selected deployment")
    try:
        total = asyncio.run(purge(dsn), loop_factory=asyncio.SelectorEventLoop)
    except Exception as exc:
        raise SystemExit(f"Checkpoint rollback stopped ({type(exc).__name__}); keep chat drained") from None
    print(f"Cleared version 2 execution state for {total} thread(s).")


if __name__ == "__main__":
    main()

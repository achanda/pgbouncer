import asyncio
import time

import psycopg
import pytest
from psycopg.rows import dict_row

from .utils import WINDOWS


async def test_pause_resume(bouncer):
    task = bouncer.asleep(0.1, times=50, sequentially=True, connect_timeout=30)

    for _ in range(5):
        await bouncer.aadmin("pause")
        await asyncio.sleep(1)
        await bouncer.aadmin("resume")
        await asyncio.sleep(1)

    await task


def test_enable_disable(bouncer):
    bouncer.test()
    bouncer.admin("disable p0")

    with pytest.raises(
        psycopg.OperationalError,
        match=r'database "p0" is disabled',
    ):
        bouncer.test()
    bouncer.admin("enable p0")
    bouncer.test()


async def test_database_restart(pg, bouncer):
    bouncer.admin("set server_login_retry=1")
    bouncer.test()
    pg.restart()
    bouncer.test()

    tasks = []
    for i in range(1, 6):
        tasks.append(bouncer.asleep(i, dbname="p0"))
        tasks.append(bouncer.asleep(i, dbname="p1"))

    await asyncio.sleep(0.5)
    if WINDOWS:
        # The SelectorEventLoop does not support async subprocesses, so we fall
        # back to regular subprocesses here.
        pg.restart()
    else:
        await pg.arestart()
    for task in tasks:
        try:
            await task
        except psycopg.OperationalError:
            pass
    bouncer.test(dbname="p0")
    bouncer.test(dbname="p1")


def test_database_change(bouncer):
    bouncer.admin("set server_lifetime=2")
    bouncer.default_db = "p1"
    assert bouncer.sql_value("select current_database()") == "p1"

    with bouncer.ini_path.open() as f:
        original = f.read()
    with bouncer.ini_path.open("w") as f:
        f.write(original.replace("dbname=p1", "dbname=p0"))
    bouncer.admin("reload")
    time.sleep(3)

    assert bouncer.sql_value("select current_database()") == "p0"


def test_reconnect(bouncer):
    pid1 = bouncer.sql_value("select pg_backend_pid()")

    bouncer.admin("reconnect")
    time.sleep(1)

    pid2 = bouncer.sql_value("select pg_backend_pid()")
    assert pid1 != pid2


async def test_pool_maintenance_reentry(bouncer):
    bouncer.admin("set server_login_retry=0")
    # Re-enter maintenance after each queue drains, including after pool removal.
    for _ in range(2):
        for dbname in ("p0", "p1", "p0"):
            await bouncer.aadmin(f"pause {dbname}")
            query = bouncer.asql("select 42", dbname=dbname)
            try:
                for _ in range(100):
                    pools = await bouncer.aadmin("show pools", row_factory=dict_row)
                    if any(
                        pool["database"] == dbname and pool["cl_waiting"] > 0
                        for pool in pools
                    ):
                        break
                    await asyncio.sleep(0.01)
                else:
                    pytest.fail("query did not enter the waiting queue")
                assert not query.done()
                await bouncer.aadmin(f"resume {dbname}")
                assert await asyncio.wait_for(query, timeout=5) == [(42,)]
            finally:
                if not query.done():
                    query.cancel()
                    await asyncio.gather(query, return_exceptions=True)
        await bouncer.aadmin("kill p0")
        await bouncer.aadmin("resume p0")


async def test_pool_maintenance_waiter_reentry(bouncer):
    bouncer.admin("set pool_mode=transaction")
    bouncer.admin("set default_pool_size=1")
    # Keep a backend busy, then verify that its release wakes a queued client.
    # Repeat after the queue drains to exercise maintenance-list re-entry.
    for _ in range(3):
        async with bouncer.acur(dbname="p1") as owner:
            await owner.execute("begin")
            await owner.execute("select 1")
            query = bouncer.asql("select 43", dbname="p1")
            try:
                for _ in range(100):
                    pools = await bouncer.aadmin("show pools", row_factory=dict_row)
                    if any(
                        pool["database"] == "p1" and pool["cl_waiting"] > 0
                        for pool in pools
                    ):
                        break
                    await asyncio.sleep(0.01)
                else:
                    pytest.fail("query did not enter the waiting queue")
                assert not query.done()
                await owner.execute("commit")
                assert await asyncio.wait_for(query, timeout=5) == [(43,)]
            finally:
                if not query.done():
                    query.cancel()
                    await asyncio.gather(query, return_exceptions=True)

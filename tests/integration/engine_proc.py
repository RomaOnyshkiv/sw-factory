"""Run one engine step in a separate process (crash/restart test).

usage: python -m tests.integration.engine_proc <mongo_url> <db_name> <task_id> start|approve
`start` hard-exits the process (os._exit) right after the run pauses, like a crash.
"""

import asyncio
import os
import sys

from fab.db.mongo import create_client
from fab.db.repos import Repos
from fab.engine.checkpointer import create_checkpointer
from fab.engine.graph import Engine
from tests.fixtures.stages import ScriptedStages


async def main(url: str, db_name: str, task_id: str, action: str) -> None:
    client = create_client(url)
    saver = create_checkpointer(url, db_name=db_name)
    eng = Engine(Repos(client[db_name]), saver, ScriptedStages(), max_fix_attempts=3)
    if action == "start":
        out = await eng.start(task_id)
        print(out.status.value, flush=True)
        os._exit(0)  # no cleanup, no graceful shutdown
    out = await eng.decide(task_id, approved=True, by="roma")
    print(out.status.value, flush=True)
    await client.close()
    saver.client.close()


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:5]))

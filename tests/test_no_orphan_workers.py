"""Worker processes never outlive the app: closing the queue ends them, and they exit when their parent dies."""

import asyncio
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

from app.db import Database
from app.events import Broker
from app.jobqueue import JobQueue, default_executor

ROOT = Path(__file__).resolve().parents[1]


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    return not (stat.exists() and stat.read_text().split()[2] == "Z")


def wait_gone(pids, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end and any(alive(p) for p in pids):
        time.sleep(0.2)
    return [p for p in pids if alive(p)]


def test_closing_the_queue_ends_worker_processes(tmp_path):
    db = Database(tmp_path / "app.db")
    db.migrate()

    async def scenario():
        q = JobQueue(db, Broker(), tmp_path, 2, storage_factory=lambda: None, executor_factory=lambda: default_executor(2, 1))
        await asyncio.get_running_loop().run_in_executor(q.executor, os.getpid)  # start the workers
        pids = [p.pid for p in q.executor._processes.values()]
        assert pids
        await q.close()
        return pids

    assert wait_gone(asyncio.run(scenario())) == []


def test_workers_exit_when_their_parent_dies():
    # A parent that starts a pool and dies without shutting it down, like a killed app or test run.
    script = textwrap.dedent(f"""
        import os, sys
        sys.path.insert(0, {str(ROOT / "server")!r})
        from app.jobqueue import default_executor
        ex = default_executor(2, 1)
        ex.submit(os.getpid).result()
        print(" ".join(str(p.pid) for p in ex._processes.values()), flush=True)
        os._exit(0)
    """)
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120, check=True)
    pids = [int(p) for p in out.stdout.split()]
    assert pids
    assert wait_gone(pids, timeout=10) == []

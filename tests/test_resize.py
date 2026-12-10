from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import socket
import subprocess
import sys
import time

import pytest

from task_scheduling import Scheduler, Scheduling, TaskSpec
from task_scheduling.control import instance_id, query, registry
from task_scheduling.progress import TaskProgress, WorkerStatus


def test_dynamic_slots_preserve_surviving_worker_numbers():
    progress = TaskProgress([], 3, 0)
    workers = [WorkerStatus(i, i, "CPU", 1, 0, 1, "working", 0) for i in range(3)]
    progress.snapshot(workers, "", now=1, width=160)
    progress.slots = 1
    frame = progress.snapshot(workers[1:], "", now=1, width=160)
    assert "smooth: waiting 1" in frame[0]
    assert frame[1].startswith("Slot 2") and frame[2].startswith("Slot 3")
    progress.slots = 4
    frame = progress.snapshot(workers[2:], "", now=1, width=160)
    assert frame[3].startswith("Slot 3") and "working" in frame[3]
    assert sum("idle" in row for row in frame) == 3


def test_live_resize_and_retry_free_requeue(tmp_path, fast_poll):
    with socket.socket(socket.AF_UNIX) as probe:
        try:
            probe.bind(str(tmp_path / "probe"))
        except PermissionError:
            pytest.skip("Unix socket binding is unavailable")
    release = tmp_path / "release"
    worker = "import os, sys, time\nwhile not any(map(os.path.exists, sys.argv[1:])): time.sleep(.02)"
    scheduler = Scheduler(tmp_path, Scheduling(max_parallel_tasks=2, max_retries=0))
    scheduler.submit_many(TaskSpec(str(i), "command", payload={"args": [sys.executable, "-c", worker, str(release), str(tmp_path / str(i))]})
                          for i in range(4))
    path = registry() / instance_id(tmp_path)

    def wait_running(count):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if path.exists() and query(path, {"command": "status"})["running"] == count:
                return
            time.sleep(.02)
        raise AssertionError(f"Expected {count} workers")

    def resize(target, mode="smooth"):
        return query(path, {"command": "resize", "target": target, "mode": mode})

    with ThreadPoolExecutor() as executor:
        future = executor.submit(scheduler.run)
        try:
            wait_running(2)
            cli = Path(sys.executable).with_name("pygpu-scheduling")
            assert path.name in subprocess.check_output([cli, "list"], text=True)
            subprocess.run([cli, "resize", str(tmp_path), "3"], check=True)
            wait_running(3)
            result = resize(1)
            assert (result["running"], result["state"], result["interrupted"]) == (3, "smooth", [])
            (tmp_path / "0").touch()
            wait_running(2)
            assert resize(1, "force")["interrupted"] == ["2"]
            wait_running(1)
        finally:
            release.touch()
        records = future.result(timeout=5)
    assert all(record.status == "complete" for record in records)
    assert [[attempt.status for attempt in record.attempts] for record in records] == [
        ["complete"], ["complete"], ["interrupted", "complete"], ["complete"]]
    assert not path.exists()

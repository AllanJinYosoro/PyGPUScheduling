import json
from pathlib import Path
import subprocess
import sys
import time
import uuid

import pytest


RUNNER = """
import sys
import time
from pathlib import Path
from task_scheduling import LocalRuntime, ResourceRequest, Scheduler, Scheduling, TaskSpec
from task_scheduling.gpu import GPU

root, uuid, budget = sys.argv[1:]
root = Path(root)
resources = ResourceRequest("cuda", int(budget))
policy = Scheduling(max_retries=0, poll_interval_seconds=1, wait_seconds=30)
def discover():
    (root / "ready").touch()
    while not (root.parent / "start").exists():
        time.sleep(.02)
    return [GPU(0, uuid, 12)]
queue = Scheduler(root, policy, runtime=LocalRuntime(discover=discover), lock_namespace=root.name)
worker = "import pathlib, sys, time; p = pathlib.Path(sys.argv[1]); (p/'live').touch()\\nwhile not (p/'release').exists(): time.sleep(.02)\\nsys.exit(int((p/'release').read_text()))"
queue.submit(TaskSpec("task", "command", resources=resources,
                      payload={"args": [sys.executable, "-c", worker, str(root)]}))
queue.run()
"""


def wait_for(predicate):
    deadline = time.monotonic() + 12
    while not predicate():
        if time.monotonic() >= deadline:
            pytest.fail("Timed out waiting for scheduler")
        time.sleep(.03)


@pytest.mark.parametrize("budget,crash", [(4, False), (8, False), (8, True)])
def test_concurrent_schedulers(tmp_path, monkeypatch, budget, crash):
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    device = f"GPU-{uuid.uuid4()}"
    roots = [tmp_path / name for name in ("one", "two")]
    processes = []
    try:
        for root in roots:
            root.mkdir()
            processes.append(subprocess.Popen([sys.executable, "-c", RUNNER, str(root), device, str(budget)]))
        wait_for(lambda: all((root / "ready").exists() for root in roots))
        (tmp_path / "start").touch()
        wait_for(lambda: any((root / "live").exists() for root in roots))
        winner = next(root for root in roots if (root / "live").exists())
        peer = next(root for root in roots if root != winner)
        if budget == 8:
            if crash:
                parent = processes[roots.index(winner)]
                parent.kill()
                parent.wait(timeout=5)
            time.sleep(1.3)
            assert not (peer / "live").exists()
            task, = json.loads((peer / "scheduler.json").read_text())["tasks"]
            assert task["status"] == "pending" and task["attempts"] == []
        else:
            wait_for(lambda: (peer / "live").exists())
        (winner / "release").write_text("1")
        wait_for(lambda: (peer / "live").exists())
        (peer / "release").write_text("0")
        for process in processes:
            process.wait(timeout=8)
        task, = json.loads((peer / "scheduler.json").read_text())["tasks"]
        assert task["status"] == "complete" and len(task["attempts"]) == 1
        if not crash:
            task, = json.loads((winner / "scheduler.json").read_text())["tasks"]
            assert task["status"] == "failed"
    finally:
        (tmp_path / "start").touch()
        for root in roots:
            if root.exists():
                (root / "release").write_text("0")
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)


def test_peer_uses_only_unconsumed_budget():
    from task_scheduling.coordination import DeviceLedger
    from task_scheduling.gpu import GPU

    device = f"GPU-{uuid.uuid4()}"
    ledger = DeviceLedger(device)
    gpu = GPU(0, device, 12)
    first = ledger.acquire(lambda: [gpu], "one", 8, 0, False, "one")
    assert first is not None
    with first.resources:
        first.started(123)
        gpu = GPU(0, device, 8, True, {123: 4})
        with ledger.locked():
            pending, exclusive = ledger.pending(gpu)
        assert pending == {"one": 4} and not exclusive
        assert ledger.acquire(lambda: [gpu], "two", 5, 0, False, "two") is None
        assert ledger.acquire(lambda: [gpu], "two", 1, 0, True, "two") is None
        second = ledger.acquire(lambda: [gpu], "two", 4, 0, False, "two")
        assert second is not None
        second.resources.close()
    with ledger.locked():
        assert ledger.pending(gpu) == ({}, False)

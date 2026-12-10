from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from task_scheduling import LocalRuntime, ResourceRequest, Scheduler, Scheduling, TaskSpec
from task_scheduling.control import ControlError
from task_scheduling.gpu import GPU


def test_ban_drain_force_and_resume_after_wait_limit(tmp_path, monkeypatch, clock):
    devices = [GPU(0, "GPU-ab1", 8), GPU(1, "GPU-ab2", 8)]
    runtime = LocalRuntime(discover=lambda: devices, stop=lambda process: None)
    policy = Scheduling(max_parallel_tasks=3, max_retries=0, poll_interval_seconds=1, wait_seconds=2)
    queue = Scheduler(tmp_path, policy, runtime=runtime)
    for i in range(4):
        queue.submit(TaskSpec(str(i), "command", resources=ResourceRequest("cuda", 4), payload={"args": [str(i)]}))

    def launch(command, **kwargs):
        finish = 2 if command == ("0",) else 12
        return SimpleNamespace(pid=100 + int(command[0]), poll=lambda: 0 if clock[0] >= finish else None)

    def commands(server, control):
        now = clock[0]
        if now == 1:
            with pytest.raises(ControlError, match="found 2"):
                control({"command": "ban", "device": "GPU-ab"})
            reply = control({"command": "ban", "device": "0"})
            assert reply["gpus"][0] == {"index": 0, "uuid": "GPU-ab1", "banned": True, "running": 2}
            assert reply["interrupted"] == []
        if now == 3:
            reply = control({"command": "status"})
            assert [gpu["running"] for gpu in reply["gpus"]] == [1, 2]
            assert control({"command": "ban", "device": "GPU-ab1", "mode": "force"})["interrupted"] == ["1"]
            assert set(control({"command": "ban", "device": "1", "mode": "force"})["interrupted"]) == {"2", "3"}
        if now == 10:
            reply = control({"command": "status"})
            assert reply["running"] == 0 and all(gpu["banned"] for gpu in reply["gpus"])
            assert control({"command": "unban", "device": "0"})["unbanned"] == ["GPU-ab1"]
            assert control({"command": "unban", "all": True})["unbanned"] == ["GPU-ab2"]
            assert control({"command": "unban", "all": True})["unbanned"] == []

    monkeypatch.setattr("task_scheduling.runtime.subprocess.Popen", launch)
    monkeypatch.setattr("task_scheduling.scheduler.control_socket", lambda root: nullcontext(True))
    monkeypatch.setattr("task_scheduling.scheduler.serve", commands)
    records = queue.run()
    assert all(record.status == "complete" for record in records)
    assert [record.attempts[0].status for record in records] == ["complete", "interrupted", "interrupted", "interrupted"]


def test_initial_bans_follow_uuid_and_parent_visibility(tmp_path, monkeypatch, clock):
    devices = [GPU(0, "GPU-aaa", 8), GPU(1, "GPU-bbb", 8), GPU(2, "GPU-ccc", 8)]
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0,1")
    policy = Scheduling(allowed_gpus=("GPU-aa",), poll_interval_seconds=1)
    runtime = LocalRuntime(discover=lambda: devices, stop=lambda process: None)
    launches = []
    queue = Scheduler(tmp_path, policy, runtime=runtime)
    queue.submit(TaskSpec("gpu", "command", resources=ResourceRequest("cuda", 1), payload={"args": ["worker"]}))

    def launch(command, **kwargs):
        launches.append(kwargs["env"]["CUDA_VISIBLE_DEVICES"])
        return SimpleNamespace(pid=100, poll=lambda: 0 if clock[0] >= 3 else None)

    def commands(server, control):
        status = control({"command": "status"})
        assert [gpu["index"] for gpu in status["gpus"]] == [0, 1]
        if clock[0] == 0:
            assert [gpu["banned"] for gpu in status["gpus"]] == [False, True]
            with pytest.raises(ControlError):
                control({"command": "unban", "device": "2"})
            assert control({"command": "unban", "all": True})["unbanned"] == ["GPU-bbb"]
            control({"command": "ban", "device": "0"})
        else:
            assert [gpu["banned"] for gpu in status["gpus"]] == [True, False]

    monkeypatch.setattr("task_scheduling.runtime.subprocess.Popen", launch)
    monkeypatch.setattr("task_scheduling.scheduler.control_socket", lambda root: nullcontext(True))
    monkeypatch.setattr("task_scheduling.scheduler.serve", commands)
    queue.run()
    assert launches == ["GPU-bbb"]
    assert policy.allowed_gpus == ("GPU-aa",)


def test_initial_bans_respect_wait_limit_without_control_socket(tmp_path, monkeypatch, clock):
    runtime = LocalRuntime(discover=lambda: [GPU(0, "GPU-a", 8)])
    queue = Scheduler(tmp_path, Scheduling(allowed_gpus=(1,), wait_seconds=2), runtime=runtime)
    queue.submit(TaskSpec("gpu", "command", resources=ResourceRequest("cuda", 1), payload={"args": ["worker"]}))
    monkeypatch.setattr("task_scheduling.scheduler.control_socket", lambda root: nullcontext(None))
    with pytest.raises(TimeoutError, match="No eligible GPU"):
        queue.run()

from collections import Counter
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import fcntl
import hashlib
import os
from pathlib import Path
import tempfile
from typing import BinaryIO, Callable, TextIO
import uuid

from .control import registry
from .gpu import GPU
from .memory import Reservation


@dataclass
class Lease:
    record: BinaryIO
    resources: ExitStack
    legacy: TextIO

    def started(self, pid: int) -> None:
        os.pwrite(self.record.fileno(), pid.to_bytes(8, "big"), 0)


class DeviceLedger:
    def __init__(self, gpu_uuid: str):
        self.uuid = gpu_uuid
        self.directory = registry("pygpu-reservations") / hashlib.sha256(gpu_uuid.encode()).hexdigest()
        self.directory.mkdir(exist_ok=True)

    @contextmanager
    def locked(self):
        with (self.directory / "admission").open("a") as gate:
            fcntl.flock(gate, fcntl.LOCK_EX)
            yield

    def pending(self, gpu: GPU) -> tuple[Counter[str], bool]:
        by_owner = Counter()
        exclusive = False
        for path in self.directory.glob("*.lease"):
            with path.open("rb") as record:
                try:
                    fcntl.flock(record, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    owner, budget, mode, _ = path.stem.split(".")
                    pid = int.from_bytes(record.read(8), "big")
                    reservation = Reservation(self.uuid, int(budget), pid or None)
                    by_owner[owner] += reservation.pending(gpu)
                    exclusive |= mode == "exclusive"
                else:
                    path.unlink()
        return by_owner, exclusive

    def acquire(self, discover: Callable[[], list[GPU]], owner: str, budget: int, margin: int,
                exclusive: bool, namespace: str) -> Lease | None:
        with self.locked(), ExitStack() as resources:
            gpu = next((device for device in discover() if device.uuid == self.uuid), None)
            if gpu is None:
                return None
            pending, held_exclusively = self.pending(gpu)
            if held_exclusively or (exclusive and (pending or gpu.busy)):
                return None
            if gpu.free_mib <= 0 or gpu.free_mib - margin - pending.total() < budget:
                return None
            path = Path(tempfile.gettempdir()) / f"{namespace}-{os.getuid()}-{self.uuid}.lock"
            legacy = resources.enter_context(path.open("a"))
            try:
                fcntl.flock(legacy, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            except BlockingIOError:
                return None
            mode = "exclusive" if exclusive else "shared"
            path = self.directory / f"{owner}.{budget}.{mode}.{uuid.uuid4().hex}.lease"
            record = resources.enter_context(path.open("xb"))
            fcntl.flock(record, fcntl.LOCK_EX)
            return Lease(record, resources.pop_all(), legacy)

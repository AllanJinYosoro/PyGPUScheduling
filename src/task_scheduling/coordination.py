from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import os
from typing import BinaryIO, Callable
import uuid

from .control import registry
from .gpu import GPU
from .memory import Reservation


@dataclass
class Lease:
    record: BinaryIO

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

    def pending(self, gpu: GPU) -> Counter[str]:
        by_owner = Counter()
        for path in self.directory.glob("*.lease"):
            with path.open("rb") as record:
                try:
                    fcntl.flock(record, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    owner, budget, *_ = path.stem.split(".")
                    pid = int.from_bytes(record.read(8), "big")
                    reservation = Reservation(self.uuid, int(budget), pid or None)
                    by_owner[owner] += reservation.pending(gpu)
                else:
                    path.unlink()
        return by_owner

    def acquire(self, discover: Callable[[], list[GPU]], owner: str, budget: int, margin: int) -> Lease | None:
        with self.locked():
            gpu = next((device for device in discover() if device.uuid == self.uuid), None)
            if gpu is None:
                return None
            pending = self.pending(gpu)
            if gpu.free_mib <= 0 or gpu.free_mib - margin - pending.total() < budget:
                return None
            path = self.directory / f"{owner}.{budget}.{uuid.uuid4().hex}.lease"
            record = path.open("xb")
            try:
                fcntl.flock(record, fcntl.LOCK_EX)
            except BaseException:
                record.close()
                raise
            return Lease(record)

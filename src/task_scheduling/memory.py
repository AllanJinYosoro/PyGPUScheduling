from dataclasses import dataclass, replace

from .gpu import GPU, eligible, matches_device, visible_devices
from .policy import Scheduling


UTILIZATION_WINDOW = 3
UTILIZATION_STEP = 5


@dataclass(frozen=True)
class Reservation:
    gpu_uuid: str
    memory_mib: int
    pid: int | None = None

    def pending(self, gpu: GPU) -> int:
        return max(0, self.memory_mib - gpu.process_memory_mib.get(self.pid, 0))


class MemoryPool:
    def __init__(self, policy: Scheduling):
        self.initial_allowed = policy.allowed_gpus
        self.policy = replace(policy, allowed_gpus=None)
        self.known: set[str] = set()
        self.banned: dict[str, GPU] = {}
        self._samples: dict[str, tuple[int, ...]] = {}
        self.devices: list[GPU] = []
        self.reservations: dict[int, Reservation] = {}

    def refresh(self, devices: list[GPU]) -> None:
        self.devices = visible_devices(devices, self.policy)
        self._samples = {
            gpu.uuid: (*self._samples.get(gpu.uuid, ()), gpu.utilization_percent)[-UTILIZATION_WINDOW:]
            for gpu in self.devices if gpu.utilization_percent is not None
        }
        for gpu in self.devices:
            if gpu.uuid not in self.known:
                self.known.add(gpu.uuid)
                if self.initial_allowed is not None and not any(matches_device(gpu, token) for token in self.initial_allowed):
                    self.banned[gpu.uuid] = gpu

    def available(self, gpu: GPU) -> int:
        reserved = sum(reservation.pending(gpu)
                       for reservation in self.reservations.values() if reservation.gpu_uuid == gpu.uuid)
        return max(0, gpu.free_mib - self.policy.memory_margin_mib - reserved)

    def _utilization_band(self, gpu: GPU) -> int:
        samples = self._samples.get(gpu.uuid)
        if not samples:
            return 100 // UTILIZATION_STEP + 1
        return sum(samples) // (len(samples) * UTILIZATION_STEP)

    def candidates(self, memory_mib: int, cooldown: dict[str, float], quarantined: set[str],
                   now: float, last_gpu: str | None = None) -> list[GPU]:
        devices = eligible(self.devices, self.policy, cooldown, quarantined.union(self.banned), now, memory_mib=0)
        return sorted((gpu for gpu in devices if self.available(gpu) >= memory_mib),
                      key=lambda gpu: (gpu.uuid == last_gpu, self._utilization_band(gpu),
                                       self.available(gpu), gpu.index))

    def reserve(self, identifier: int, gpu: GPU, memory_mib: int) -> None:
        self.reservations[identifier] = Reservation(gpu.uuid, memory_mib)

    def started(self, identifier: int, pid: int) -> None:
        self.reservations[identifier] = replace(self.reservations[identifier], pid=pid)

    def release(self, identifier: int) -> None:
        self.reservations.pop(identifier, None)

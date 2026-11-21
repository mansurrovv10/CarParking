"""Driver boundary; physical protocol stays deliberately unimplemented."""

from typing import Protocol


class BarrierDriver(Protocol):
    def execute(self, command: str, idempotency_key: str) -> str: ...


class VirtualBarrierDriver:
    """Explicit software simulation. It never opens a physical controller."""

    def execute(self, command: str, idempotency_key: str) -> str:
        if command not in {"OPEN", "CLOSE"} or not idempotency_key:
            raise ValueError("invalid virtual barrier command")
        return "simulated"


class PhysicalBarrierDriver:
    """Fail-closed placeholder until controller and sensor hardware are selected."""

    enabled = False

    def execute(self, command: str, idempotency_key: str) -> str:
        raise NotImplementedError("Physical barrier adapter is disabled: controller protocol unknown")

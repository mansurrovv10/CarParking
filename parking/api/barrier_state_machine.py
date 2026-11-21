"""Pure virtual-barrier state transitions, independent of DB and hardware."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum


class WorkflowState(StrEnum):
    PENDING = "PENDING"
    OPENED = "OPENED"
    PASSAGE_CONFIRMED = "PASSAGE_CONFIRMED"
    COMPLETED = "COMPLETED"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"


class ControllerState(StrEnum):
    UNKNOWN = "UNKNOWN"
    OPENING = "OPENING"
    OPEN = "OPEN"
    PASSAGE_CONFIRMED = "PASSAGE_CONFIRMED"
    CLOSING = "CLOSING"
    CLOSED = "CLOSED"
    BLOCKED = "BLOCKED"


@dataclass
class BarrierStateMachine:
    workflow: WorkflowState = WorkflowState.PENDING
    controller: ControllerState = ControllerState.OPENING
    passage_at: datetime | None = None
    zone_clear_at: datetime | None = None
    obstacle_at: datetime | None = None
    recovery_reason: str | None = None

    def acknowledge(self, command: str, result: str) -> str | None:
        """Apply a controller ACK; return REOPEN when a close is obstructed."""
        if (command == "CLOSE" and self.workflow == WorkflowState.COMPLETED
                and self.controller == ControllerState.CLOSED):
            return None
        if command == "OPEN" and self.controller in {
                ControllerState.OPEN, ControllerState.PASSAGE_CONFIRMED
        } and result == "acknowledged":
            return None
        if result != "acknowledged":
            self.workflow = WorkflowState.RECOVERY_REQUIRED
            self.controller = ControllerState.UNKNOWN
            return None
        if command == "OPEN":
            if self.controller != ControllerState.OPENING:
                self.workflow = WorkflowState.RECOVERY_REQUIRED
                self.controller = ControllerState.UNKNOWN
                return None
            if self.workflow == WorkflowState.PASSAGE_CONFIRMED or self.passage_at is not None:
                self.workflow = WorkflowState.PASSAGE_CONFIRMED
                self.controller = ControllerState.PASSAGE_CONFIRMED
            else:
                self.controller = ControllerState.OPEN
                if self.workflow in {WorkflowState.PENDING, WorkflowState.RECOVERY_REQUIRED}:
                    self.workflow = WorkflowState.OPENED
            self.recovery_reason = None
        elif command == "CLOSE":
            if self.controller != ControllerState.CLOSING:
                self.workflow = WorkflowState.RECOVERY_REQUIRED
                self.controller = ControllerState.UNKNOWN
                return None
            self.workflow = WorkflowState.COMPLETED
            self.controller = ControllerState.CLOSED
        else:
            self.workflow = WorkflowState.RECOVERY_REQUIRED
            self.controller = ControllerState.UNKNOWN
        return None

    def passage_completed(self, observed_at: datetime) -> None:
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ValueError("passage observation must be timezone-aware")
        if self.workflow != WorkflowState.OPENED or self.controller != ControllerState.OPEN:
            if self.workflow == WorkflowState.PASSAGE_CONFIRMED and self.passage_at == observed_at:
                return
            raise ValueError("passage is valid only after an acknowledged OPEN")
        self.passage_at = observed_at
        self.workflow = WorkflowState.PASSAGE_CONFIRMED
        self.controller = ControllerState.PASSAGE_CONFIRMED

    def zone_clear(self, observed_at: datetime, clear: bool) -> None:
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ValueError("zone observation must be timezone-aware")
        self.zone_clear_at = observed_at if clear else None

    def obstacle(self, observed_at: datetime, detected: bool) -> str | None:
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ValueError("obstacle observation must be timezone-aware")
        if not detected:
            self.obstacle_at = None
            return None
        self.obstacle_at = observed_at
        if self.controller == ControllerState.CLOSING:
            self.workflow = WorkflowState.RECOVERY_REQUIRED
            self.controller = ControllerState.OPENING
            self.recovery_reason = "obstacle during close; safe reopen requested"
            return "REOPEN"
        self.controller = ControllerState.BLOCKED
        return None

    def close_allowed(self, now: datetime, freshness: timedelta = timedelta(seconds=5)) -> bool:
        if now.tzinfo is None or now.utcoffset() is None:
            return False
        if not self.passage_at or not self.zone_clear_at:
            return False
        if (self.passage_at.tzinfo is None or self.zone_clear_at.tzinfo is None
                or self.passage_at.utcoffset() is None or self.zone_clear_at.utcoffset() is None
                or self.passage_at > now or self.zone_clear_at > now
                or self.zone_clear_at < self.passage_at):
            return False
        if now - self.zone_clear_at > freshness:
            return False
        if self.obstacle_at:
            return False
        return True

    def begin_close(self, now: datetime) -> bool:
        if self.workflow != WorkflowState.PASSAGE_CONFIRMED or not self.close_allowed(now):
            return False
        self.controller = ControllerState.CLOSING
        return True

    def timeout(self, reason: str = "controller timeout") -> None:
        self.workflow = WorkflowState.RECOVERY_REQUIRED
        self.controller = ControllerState.UNKNOWN
        self.recovery_reason = reason


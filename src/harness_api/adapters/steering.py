"""Optional native steering contract. Provider identifiers stay inside the supervisor."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

SCOPES = {"runs:steer", "runs:execute", "conversations:write", "conversations:read"}
Evidence = Literal["acknowledged", "delivered", "rejected"]


@dataclass(frozen=True)
class SteeringCapabilities:
    modes: tuple[str, ...] = ("normal", "plan", "goal")
    native: bool = True
    ordered: bool = True
    acknowledgment: str = "native_turn"
    delivery_evidence: str = "native_user_message"


@dataclass(frozen=True)
class ActiveTurn:
    thread: str
    turn: str


@dataclass(frozen=True)
class SteeringInstruction:
    id: str
    message: str


@dataclass(frozen=True)
class SteeringResult:
    status: Literal["acknowledged", "delivered", "rejected", "uncertain"]
    error: str | None = None


@dataclass(frozen=True)
class SteeringObserver:
    opened: Callable[[ActiveTurn], None]
    closed: Callable[[str], None]
    evidence: Callable[[ActiveTurn, str, Evidence], None]


class SteeringDriver(Protocol):
    observer: SteeringObserver | None

    @staticmethod
    def steering_capabilities() -> SteeringCapabilities: ...
    def active_turn(self) -> ActiveTurn | None: ...
    async def steer(
        self, instruction: SteeringInstruction, expected_turn: ActiveTurn
    ) -> SteeringResult: ...

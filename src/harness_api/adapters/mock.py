"""Deterministic offline protocol fixture. No shell, network, or provider credentials."""

import asyncio
import base64

from ..common import Fault, uid
from ..config import CODEX_DEFAULT_EFFORT, ROUTES, Harness, Model
from ..services.files import fixture_png
from .steering import ActiveTurn, SteeringCapabilities, SteeringResult


def configure(cfg):
    cfg = cfg.model_copy(deep=True)
    for provider in set(ROUTES.values()):
        default = f"mock-{provider}"
        efforts = ["provider_default", "low", "medium", "high"]
        if provider == "codex":
            efforts.append(CODEX_DEFAULT_EFFORT)
        cfg.harnesses[provider] = Harness(
            enabled=True,
            default_model=default,
            default_reasoning_effort=CODEX_DEFAULT_EFFORT if provider == "codex" else "provider_default",
            models={
                default: Model(efforts=efforts),
                default + "-alt": Model(efforts=["provider_default", "high"], default_effort="high"),
            },
            image_orchestrator=default,
            image_generator="fixture",
            allow_model_override=True,
            allow_effort_override=True,
        )
    return cfg


class Mock:
    def __init__(self, registry):
        self.registry = registry
        self.native_id = uid("mock")
        self.healthy = True

    observer = None
    active = None

    @staticmethod
    def steering_capabilities():
        return SteeringCapabilities(native=False, acknowledgment="fixture", delivery_evidence="fixture")

    def active_turn(self):
        return self.active

    async def steer(self, instruction, expected_turn):
        if expected_turn != self.active:
            return SteeringResult("rejected", "turn_mismatch")
        self.registry.interventions.append((self.active, instruction))
        self.observer.evidence(self.active, instruction.id, "acknowledged")
        self.observer.evidence(self.active, instruction.id, "delivered")
        return SteeringResult("delivered")

    async def start(self, c, r):
        self.search_mode = r.get("search_mode", "disabled")
        self.registry.starts += 1
        previous = c.get("native", {})
        if previous.get("id", "").startswith("mock_") and not self.registry.fail_resume:
            self.native_id = previous["id"]
            return "native_resumed"
        return "reconstructed" if c["history"] else "started"

    async def close(self):
        self.healthy = False
        self.registry.stops += 1

    async def turn(self, c, r):
        observer = self.observer
        if observer:
            self.active = ActiveTurn(self.native_id, uid("native"))
            observer.opened(self.active)
        try:
            if self.search_mode != "disabled":
                yield dict(type="search_turn", native=self.active.turn if self.active else uid("native"))
            async for event in self.exchange(c, r):
                yield event
        finally:
            if observer and self.observer is observer:
                observer.closed("turn_ended")
                self.active = None

    async def exchange(self, c, r):
        self.registry.commands.append((r["id"], r["effective"].copy(), r["dispatch_id"]))
        text = r["prompt"]
        if r["mode"] != "image" and not (
            r.get("tools") and "tool_result" not in r and text.startswith("[tool]")
        ):
            yield {"type": "activity", "text": "Fixture started working."}
        if text.startswith("[hold]"):
            await self.registry.hold.wait()
        if text.startswith("[crash]"):
            self.healthy = False
            raise Fault(502, "worker_exited", "Worker exited before acknowledgement.")
        if r["mode"] == "image":
            yield {"type": "image", "data": base64.b64encode(fixture_png()).decode()}
            return
        if r.get("tools") and "tool_result" not in r and text.startswith("[tool]"):
            yield {
                "type": "client_tool",
                "name": r["tools"][0]["function"]["name"],
                "arguments": {"query": "fixture"},
            }
            return
        if (text.startswith("[ask]") or r["mode"] == "plan") and "answer" not in r:
            if r.get("interaction_mode") == "stateless":
                yield {"type": "text", "text": "Which storage strategy should the project use?"}
                return
            yield {
                "type": "question",
                "questions": [
                    {
                        "id": "choice",
                        "type": "single_select",
                        "text": "Which storage strategy should the project use?",
                        "options": [
                            {"id": "sqlite", "label": "SQLite"},
                            {"id": "other", "label": "Another storage engine"},
                        ],
                        "allow_free_text": True,
                        "recommended": "sqlite",
                    }
                ],
            }
            return
        if text.startswith("[permission]") and "decision" not in r:
            yield {
                "type": "permission",
                "operation": {"type": "read", "target": "registered-mount:fixture", "access": "read_only"},
                "justification": "Read a synthetic test reference.",
            }
            return
        if r["mode"] == "plan":
            answer = "Reviewable fixture plan\n1. Inspect the uploaded project.\n2. Apply changes.\n3. Verify the artifact."
        elif r["mode"] == "goal":
            yield {"type": "artifact", "name": "result.txt", "bytes": b"Deterministic fixture result\n"}
            yield {"type": "task", "status": "verified", "evidence": "Fixture artifact created."}
            answer = "Fixture goal complete. Download result.txt."
        elif "tool_result" in r:
            answer = "Received client tool result."
        elif "decision" in r:
            answer = "Decision recorded: " + r["decision"]
        elif "answer" in r:
            answer = "Answer recorded."
        elif text == "[history]":
            answer = "\n".join(m["content"] for m in c["history"])
        else:
            answer = "Mock response: " + text
        for part in (answer[:12], answer[12:]):
            if part:
                yield {"type": "text", "text": part}
            await asyncio.sleep(0)

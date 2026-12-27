"""One opt-in Chat request from a trusted backend. Render source fields as untrusted text."""

import json
from uuid import uuid4


def research(api, prompt):
    """Yield answer deltas and public evidence independently. The caller supplies a Harness HTTPS client."""
    with api.stream(
        "POST",
        "chat/completions",
        headers={"X-Harness-Search-Evidence": "true", "Idempotency-Key": str(uuid4())},
        json={
            "model": "harness-api-codex",
            "messages": [{"role": "user", "content": prompt}],
            "tool_ids": ["server:websearch"],
            "stream": True,
        },
    ) as response:
        response.raise_for_status()
        # Keep these IDs for GET /harness/conversations/{cid}/events?run_id={rid}
        yield (
            "binding",
            (response.headers["x-harness-conversation-id"], response.headers["x-harness-run-id"]),
        )
        for line in response.iter_lines():
            if line == "data: [DONE]":
                return
            if not line.startswith("data: "):
                continue
            chunk = json.loads(line[6:])
            if "error" in chunk:
                raise RuntimeError(chunk["error"]["code"])
            if event := chunk.get("harness", {}).get("event"):
                # Deduplicate inline events and replay by (conversation_id, id).
                # Group by (run_id, data.turn_id, data.search_id), preserving source.position.
                yield "evidence", event
            for choice in chunk.get("choices", []):
                if text := choice["delta"].get("content"):
                    yield "answer", text
        raise RuntimeError("Stream interrupted. Resume event replay using the saved binding.")


if __name__ == "__main__":
    import argparse
    import sys

    from harness_api.client import client

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="Send one real research request")
    args = parser.parse_args()
    with client() as api:
        for kind, value in research(
            api,
            "Research the latest developments in quantum computing and compare three recent announcements.",
        ):
            if kind == "answer":
                print(value, end="", flush=True)
            elif kind == "evidence":
                # A Reasoning panel can consume value["data"] without logging private fields.
                print(value["id"], value["type"], value["data"].get("retrieval", ""), file=sys.stderr)

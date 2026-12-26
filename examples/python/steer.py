"""Pass the run ID from response headers and the turn token seen by the user."""

import re

import httpx


def steer(api: httpx.Client, run_id: str, turn_id: str, key: str, message: str) -> dict:
    """Use an authenticated HTTPS client rooted at /v1/. Save the key before sending."""
    if api.base_url.scheme != "https" or not re.fullmatch(r"run_[0-9a-f]{32}", run_id):
        raise ValueError("Supply an HTTPS client and valid run ID")
    response = api.post(
        f"harness/runs/{run_id}/steer",
        json={"message": message},
        headers={"X-Harness-Turn-Id": turn_id, "Idempotency-Key": key},
        follow_redirects=False,
    )
    response.raise_for_status()
    # Receipt and delivery are separate. Use the returned ID to follow SSE or poll.
    return response.json()

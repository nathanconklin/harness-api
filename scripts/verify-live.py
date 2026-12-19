"""Opt-in smoke test of a qualified route. Uses real provider capacity."""

import argparse
import base64
import hashlib
import struct
import uuid

from harness_api.client import client
from harness_api.config import IMAGE, ROUTES


def require(value, message):
    if not value:
        raise SystemExit(message)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model", required=True, choices=sorted(ROUTES))
    p.add_argument("--profile", required=True, choices=["linux", "wsl2", "windows", "macos"])
    p.add_argument(
        "--live",
        action="store_true",
        required=True,
        help="Use the authenticated live provider and retain its conversation",
    )
    args = p.parse_args()
    with client() as api:

        def request(method, path, **kwargs):
            result = api.request(method, path, **kwargs)
            require(
                result.is_success,
                f"HTTP {result.status_code} on {path.split('/')[0]}. Inspect local status.",
            )
            return result

        capabilities = request("GET", "harness/capabilities").json()
        require(capabilities.get("simulation") is False, "Refusing to count simulated results as live.")
        require(capabilities["execution_profile"] == args.profile, "Unexpected execution boundary.")
        require(
            any(v["id"] == args.model for v in capabilities["models"]),
            "The chosen route has no qualification.",
        )
        key = {"Idempotency-Key": str(uuid.uuid4())}
        if args.model == IMAGE:
            path = "images/generations"
            body = dict(
                model=IMAGE,
                prompt="An autumn view of a university campus in watercolor",
                n=1,
                size="1024x1024",
                output_format="png",
            )
        else:
            path = "responses"
            body = dict(
                model=args.model, input="Remember the color cerulean in this conversation. Reply briefly."
            )
        result = request("POST", path, json=body, headers=key)
        cid = result.headers["x-harness-conversation-id"]
        rid = result.headers["x-harness-run-id"]
        retried = request("POST", path, json=body, headers=key)
        require(
            retried.content == result.content
            and retried.headers["x-harness-run-id"] == rid
            and retried.headers["x-harness-conversation-id"] == cid,
            "Idempotency failed.",
        )
        session = "harness/sessions/" + cid
        status = request("GET", session).json()
        require(status["model"] == args.model and status["session_id"], "No matching session.")
        stopped = request("POST", session + "/stop").json()
        require(stopped["session_id"] is None, "Worker not stopped.")
        if args.model == IMAGE:
            data = result.json()["data"]
            require(len(data) == 1, "Expected one image.")
            img = base64.b64decode(data[0]["b64_json"], validate=True)
            require(
                img.startswith(b"\x89PNG\r\n\x1a\n") and struct.unpack(">II", img[16:24]) == (1024, 1024),
                "Unexpected PNG.",
            )
            run = request("GET", "harness/runs/" + rid).json()
            require(run["status"] == "completed" and len(run["artifacts"]) == 1, "Missing artifact.")
            stored = request("GET", "files/" + run["artifacts"][0] + "/content").content
            require(stored == img, "Downloaded artifact differs from image response.")
            print("Image validated", hashlib.sha256(img).hexdigest())
        else:
            require(result.json()["status"] == "completed", "First turn incomplete.")
            restored = request("POST", session + "/start").json()
            require(
                restored["session_id"] != status["session_id"]
                and restored["recovery_outcome"] in ("native_resumed", "reconstructed"),
                "Worker recovery failed.",
            )
            second = request(
                "POST",
                "responses",
                json={
                    "model": args.model,
                    "conversation": cid,
                    "input": "What color did I ask you to remember? Give the color only.",
                },
                headers={"Idempotency-Key": str(uuid.uuid4())},
            )
            require(
                any(
                    "cerulean" in part.get("text", "").casefold()
                    for msg in second.json()["output"]
                    for part in msg.get("content", [])
                ),
                "Conversation context check failed.",
            )
            request("POST", session + "/stop")
        print("Passed", args.profile, args.model, "Retained conversation", cid)


if __name__ == "__main__":
    main()

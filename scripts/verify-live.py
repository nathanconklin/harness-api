"""Opt-in smoke test of a qualified route. Uses real provider capacity."""

import argparse
import base64
import hashlib
import json
import secrets
import struct
import time
import uuid

from harness_api.client import client
from harness_api.config import CODEX_DEFAULT_IMAGE, IMAGE, ROUTES


def require(value, message):
    if not value:
        raise SystemExit(message)


def workspace_test(api, reviewer, route):
    """Synthetic, retained project. The operator must inspect every command before approval."""
    marker = secrets.token_hex(16)

    def call(connection, method, path, **kwargs):
        result = connection.request(method, path, **kwargs)
        require(result.is_success, f"{method} {path} returned HTTP {result.status_code}.")
        return result

    upload = call(
        api, "POST", "files", data={"purpose": "user_data"}, files={"file": ("source.txt", marker)}
    ).json()
    first = call(
        api,
        "POST",
        "responses",
        json={
            "model": route,
            "input": "/plan Copy uploads/source.txt to result.txt byte for byte. Propose a read-only cmp check. Do not print file contents.",
            "harness": {"attachments": [{"file_id": upload["id"]}]},
        },
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    cid = first.headers["x-harness-conversation-id"]
    path = "harness/conversations/" + cid
    print("Retained test project", cid)
    call(api, "POST", "harness/sessions/" + cid + "/stop")
    items = call(reviewer, "GET", "harness/conversations?limit=100").json()["data"]
    record = next((c for c in items if c["id"] == cid), None)
    require(
        record and record["plans"],
        "A plan is not ready. Review outstanding interactions with the owner key.",
    )
    plan = record["plans"][-1]
    print(json.dumps(plan, indent=2, ensure_ascii=True))
    require(plan.get("checks"), "No independent checks were proposed.")
    require(
        input("Review commands and criteria. Type approve to run this project > ") == "approve",
        "Stopped before approval.",
    )
    call(
        reviewer,
        "POST",
        "harness/plans/" + plan["id"] + "/approve",
        json={"conversation_id": cid, "revision": plan["revision"]},
    )
    run = call(
        api, "POST", path + "/runs", json={"input": "/goal"}, headers={"Idempotency-Key": str(uuid.uuid4())}
    ).json()
    deadline = time.monotonic() + 1800
    while run["status"] in ("queued", "running") and time.monotonic() < deadline:
        time.sleep(1)
        run = call(reviewer, "GET", "harness/runs/" + run["id"]).json()
    require(
        run["status"] == "completed" and run["steps"][-1]["status"] == "verified",
        "Goal incomplete. Inspect the retained project and run before continuing.",
    )
    files = call(reviewer, "GET", path + "/files").json()["data"]
    result = next((row for row in files if row["path"] == "result.txt"), None)
    require(
        result and call(reviewer, "GET", "files/" + result["id"] + "/content").content == marker.encode(),
        "Output failed independent byte comparison.",
    )
    call(api, "POST", "harness/sessions/" + cid + "/stop")
    data = call(reviewer, "POST", path + "/export").content
    imported = call(reviewer, "POST", "harness/conversations/import", content=data).json()["id"]
    copied = call(api, "GET", "harness/conversations/" + imported + "/files").json()["data"]
    require(
        any(x["path"] == "result.txt" and x["sha256"] == result["sha256"] for x in copied),
        "Import mismatch.",
    )
    print("Verified result and imported copy", imported)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--model", required=True, choices=sorted([*ROUTES, CODEX_DEFAULT_IMAGE]))
    p.add_argument("--profile", required=True, choices=["linux", "wsl2", "windows", "macos"])
    p.add_argument(
        "--live",
        action="store_true",
        required=True,
        help="Use the authenticated live provider and retain its conversation",
    )
    p.add_argument(
        "--workspace",
        action="store_true",
        help="Use additional real requests for a retained project, plan review, goal and portable copy",
    )
    p.add_argument(
        "--second-profile",
        help="Named same-owner harness-client profile for independent approval and download",
    )
    args = p.parse_args()
    route = IMAGE if args.model == CODEX_DEFAULT_IMAGE else args.model
    require(not args.workspace or route != IMAGE, "Choose a text route for workspace checks.")
    require(not args.second_profile or args.workspace, "Use --workspace for the second device.")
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
            any(v["id"] == route for v in capabilities["models"]),
            "The chosen route has no qualification.",
        )
        key = {"Idempotency-Key": str(uuid.uuid4())}
        if route == IMAGE:
            require(
                request("GET", "models/" + args.model).json()["id"] == IMAGE, "Image model unavailable."
            )
            path = "images/generations"
            body = dict(
                model=args.model,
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
        require(status["model"] == route and status["session_id"], "No matching session.")
        stopped = request("POST", session + "/stop").json()
        require(stopped["session_id"] is None, "Worker not stopped.")
        if route == IMAGE:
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
        if args.workspace:
            if args.second_profile:
                with client(args.second_profile) as reviewer:
                    require(
                        api.headers["authorization"] != reviewer.headers["authorization"],
                        "Use distinct device keys.",
                    )
                    workspace_test(api, reviewer, args.model)
            else:
                workspace_test(api, api, args.model)
        print("Passed", args.profile, args.model, "Retained conversation", cid)


if __name__ == "__main__":
    main()

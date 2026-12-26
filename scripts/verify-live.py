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


def steering_test(api, request, model):
    """Exercise the public API against a real worker. Retain all evidence for review."""
    caps = model["steering"]
    require(
        model["transport"] == "codex-app-server"
        and caps["native"]
        and caps["authorized"]
        and {"normal", "plan", "goal"} <= set(caps["modes"])
        and "isolated_commands" in model["features"],
        "Use a qualified App Server route and an initiating device with steering and goal privileges.",
    )
    cid = request("POST", "conversations", json={}).json()["id"]
    path = "harness/conversations/" + cid
    print("Retained steering project", cid, flush=True)
    ready = 'First call harness_progress with exactly steering-ready. Then use harness_exec with argv ["sleep","5"] to allow live input. '

    def exercise(mode, prompt):
        payload = dict(model=model["id"], input=prompt)
        run = request(
            "POST", path + "/runs", json=payload, headers={"Idempotency-Key": str(uuid.uuid4())}
        ).json()
        rid = run["id"]
        root = "harness/runs/" + rid
        require(run["mode"] == mode and run["conversation_id"] == cid, "Unexpected run identity or mode.")
        token = marker = receipt = session = None
        events = []
        deadline = time.monotonic() + 600
        with api.stream("GET", path + "/events", params={"run_id": rid}) as stream:
            require(stream.is_success, "Cannot open run event stream.")
            for line in stream.iter_lines():
                require(time.monotonic() < deadline, "Timed out waiting for steering evidence.")
                if not line.startswith("data: "):
                    continue
                e = json.loads(line[6:])
                require(
                    e["run_id"] == rid
                    and e["conversation_id"] == cid
                    and (not events or e["id"] > events[-1]["id"]),
                    "Incorrect event order or identity.",
                )
                events.append(e)
                kind, data = e["type"], e["data"]
                if kind == "turn.steering_opened":
                    require(not token, "A second turn or steering window was opened.")
                    token = data["turn_id"]
                if kind == "activity.delta" and "steering-ready" in data["text"] and not marker:
                    state = request("GET", root).json()
                    session = request("GET", "harness/sessions/" + cid).json()["session_id"]
                    require(
                        token and session and state["steering"]["active_turn_id"] == token,
                        "Lost active turn.",
                    )
                    marker = "STEER_" + secrets.token_hex(12)
                    message = "Use this exact label in the final answer for this turn: " + marker
                    if mode == "plan":
                        message += ". Include that label in the plan explanation only, keeping all implementation requirements unchanged."
                    headers = {"X-Harness-Turn-Id": token, "Idempotency-Key": str(uuid.uuid4())}
                    response = request("POST", root + "/steer", json={"message": message}, headers=headers)
                    receipt = response.json()
                    retry = request("POST", root + "/steer", json={"message": message}, headers=headers)
                    require(
                        response.status_code == 202
                        and retry.status_code == 200
                        and retry.json()["id"] == receipt["id"],
                        "Steering receipt or retry failed.",
                    )
                if kind == "exchange.completed":
                    break
                require(
                    not kind.startswith("run.") or kind in {"run.queued", "run.running", "run.completed"},
                    "Run interrupted or waiting for review. Inspect the retained project.",
                )
        require(receipt and events[-1]["type"] == "exchange.completed", "No completed steered turn.")
        types = [e["type"] for e in events]
        require(
            all(
                types.count(k) == 1
                for k in (
                    "run.running",
                    "run.completed",
                    "turn.steering_opened",
                    "turn.steering_closed",
                    "steering.received",
                    "steering.acknowledged",
                    "steering.delivered",
                )
            ),
            "Incomplete delivery evidence or turn restarted.",
        )
        require(
            any(
                e["type"] == "text.delta" and marker in e["data"]["text"]
                for e in events[types.index("steering.delivered") + 1 :]
            ),
            "No observable steering effect after delivery.",
        )
        state = request("GET", root).json()
        require(
            state["status"] == "completed"
            and state["attempt"] == 1
            and request("GET", "harness/sessions/" + cid).json()["session_id"] == session,
            "Run or worker changed.",
        )
        history = request("GET", path + "/steering", params={"run_id": rid}).json()["data"]
        saved = request("GET", root + "/steering/" + receipt["id"]).json()
        require(
            history == [saved]
            and saved["message"] == message
            and saved["status"] == "delivered"
            and saved["turn_id"] == token
            and saved["acknowledged_at"]
            and saved["delivered_at"],
            "Intervention history mismatch.",
        )
        replay = request(
            "GET",
            path + "/events",
            params={"run_id": rid, "poll": "true"},
            headers={"Last-Event-ID": str(saved["received_event_seq"] - 1)},
        ).json()["data"]
        require(
            replay == events[types.index("steering.received") :], "Event replay differs from the stream."
        )
        late = api.post(
            root + "/steer",
            json={"message": message},
            headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
        )
        require(late.status_code == 409, "A closed turn accepted an instruction.")
        if mode == "goal":
            require(
                state["steps"] and state["steps"][-1]["status"] == "verified",
                "Independent verification failed.",
            )
        print("Verified live steering", mode, rid, flush=True)
        return events

    exercise("normal", ready + "Give a short greeting with a label.")
    plan_events = exercise(
        "plan",
        "/plan "
        + ready
        + "Plan this exact task and include these instructions for its execution. "
        + ready
        + "Write the single line ready to steering.txt. Verify with grep -Fxq ready steering.txt. "
        "The user may choose any label for the final explanation during execution. Keep the file unchanged by label choices. "
        "Use harness_propose_checks for the plan.",
    )
    plan = next((e["data"] for e in plan_events if e["type"] == "plan.created"), None)
    require(plan and plan.get("checks"), "Plan missing verification commands.")
    print(json.dumps(plan, indent=2, ensure_ascii=True))
    require(
        input("Review the plan and commands. Type approve to execute this goal > ") == "approve",
        "Stopped before goal approval.",
    )
    request(
        "POST",
        "harness/plans/" + plan["id"] + "/approve",
        json={"conversation_id": cid, "revision": plan["revision"]},
    )
    exercise("goal", "/goal")
    request("POST", "harness/sessions/" + cid + "/stop")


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
        "--steering",
        action="store_true",
        help="Exercise same-turn steering in a retained normal run, plan and explicitly reviewed goal",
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
    require(not args.steering or route != IMAGE, "Choose a text route for steering checks.")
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
        if args.steering:
            steering_test(api, request, next(v for v in capabilities["models"] if v["id"] == route))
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

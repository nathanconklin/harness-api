"""One chronological projection for Chat, Responses and durable conversation events."""

from ..adapters.public_reasoning import sanitized
from ..common import require
from ..search.evidence import safe_metadata
from ..security import check_content

LABELS = {"status": "Status", "tool": "Tool", "progress": "Progress", "commentary": "Commentary"}


def responses_summaries(run):
    return run["endpoint"] == "responses" and run["requested"].get("reasoning_summary") in (
        "auto",
        "concise",
        "detailed",
    )


class Activity:
    def __init__(self, cfg, db, run, evidence):
        self.config, self.db, self.run, self.evidence = cfg.codex_reasoning, db, run, evidence
        self.enhanced = "reasoning_summary" in run["effective"]
        self.standard = responses_summaries(run)
        self.parts = []
        self.items = {}
        self.indices = {}
        self.previous = None
        self.previous_message = None
        self.managed = self.bytes = self.updates = 0
        if self.enhanced:
            run.setdefault("public_activity", {})

    def search(self):
        self.previous = self.previous_message = None
        if self.standard:
            for sid in self.evidence.calls:
                self.items.setdefault(sid, None)

    def output_items(self):
        calls = self.evidence.calls if self.evidence else {}
        if not self.standard:
            return [call for call in calls.values() if call]
        result = []
        for sid, item in self.items.items():
            if item:
                for part in item["summary"]:
                    part["text"] = "".join(part["text"])
                result.append(item)
            elif calls.get(sid):
                result.append(calls[sid])
        return result

    def publish(self, text, **metadata):
        check_content(text)
        self.parts.append(text)
        self.db.event(
            self.run["conversation_id"],
            self.run["id"],
            "activity.delta",
            dict(output_id=self.run["output_id"], text=text, **metadata),
        )

    def observe(self, event):
        text = event["text"]
        source = event.get("source", "progress")
        if not self.enhanced or source not in ("reasoning_summary", "commentary"):
            self.managed += 1
            require(
                self.managed <= 500 and len(text) <= 2048,
                502,
                "activity_limit",
                "Too many activity updates.",
            )
            if self.enhanced:
                text = sanitized(text)
                if text is None:
                    self.run["public_activity"]["withheld"] = True
                    return
            elif self.evidence:
                text = safe_metadata(text)
            if not self.enhanced:
                self.publish(("\n" if self.parts else "") + text)
                changed = text != self.previous_message
                self.previous_message = text
                return changed and bool(text.strip())
        else:
            self.bytes += len(text.encode())
            self.updates += 1
            if (
                self.bytes > self.config.max_public_text_bytes
                or self.updates > self.config.max_public_updates
            ):
                self.run["public_activity"]["truncated"] = True
                return
        iid = event.get("item_id")
        index = event.get("summary_index")
        key = (source, iid, index)
        if (
            source in ("commentary", "progress")
            and self.previous_message == text
            and (not iid or self.previous != key)
        ):
            return
        self.previous_message = text if source in ("commentary", "progress") else None
        prefix = ""
        if not iid or self.previous != key:
            prefix = "\n\n" if self.parts else ""
            if source in LABELS:
                prefix += "**" + LABELS[source] + "** "
        self.previous = key
        data = dict(source=source, prefix_length=len(prefix))
        if iid:
            data.update(item_id=iid)
        if source == "reasoning_summary":
            data.update(summary_index=index)
            if self.standard:
                item = self.items.setdefault(iid, dict(id=iid, type="reasoning", summary=[]))
                section = self.indices.setdefault((iid, index), len(item["summary"]))
                if section == len(item["summary"]):
                    item["summary"].append(dict(type="summary_text", text=[]))
                item["summary"][section]["text"].append(text)
                data["response_summary_index"] = section
        self.publish(prefix + text, **data)
        return source != "status" and bool(text.strip())

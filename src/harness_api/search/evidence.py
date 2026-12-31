"""Durable per-turn observations. No HTTP access or model calls during replay."""

import ipaddress
import re
from urllib.parse import unquote, unquote_plus, urlsplit, urlunsplit

from ..common import digest, encode, require, uid
from ..security import SENSITIVE
from .models import EffectiveSearchPolicy, SearchResult

# Keep a Markdown URL label and its destination separate during redaction.
LINK = re.compile(r"https?://(?:[^\s<>\x00-\x1f\x7f\"'\]]|\](?!\())+", re.I)
LINK_LABEL = re.compile(r"\[[^\[\]\r\n]*\](?=\()")
PRIVATE_PARAMETER = re.compile(
    r"[?&#;]\s*(?:"
    r"(?:[\w.-]+[-_.])?(?:token|key|secret|signature|sig|password|passwd|credential|credentials)"
    r"|apikey|accesstoken|refreshtoken|idtoken|clientsecret|auth|authorization|session_?id|jwt"
    r"|awsaccesskeyid|googleaccessid"
    r"|x-(?:amz|goog)-[\w-]+"
    r")\s*=",
    re.I,
)
MAX_BYTES = 1024 * 1024
PUBLIC_EVENTS = ("web_search.", "web_page.", "source.", "citation.")


def public_url(url):
    """Only the validated base URL may enter research metadata."""
    if not isinstance(url, str) or len(url) > 4096 or not LINK.fullmatch(url):
        return None
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if (
            not host
            or parsed.username is not None
            or "\\" in url
            or "%" in host
            or parsed.port not in (None, 80, 443)
            or host.rstrip(".").endswith((".local", ".internal", ".localhost"))
        ):
            return None
        try:
            ip = ipaddress.ip_address(host)
            if not ip.is_global or ip.is_multicast:
                return None
        except ValueError:
            if "." not in host or re.fullmatch(
                r"(?i:(?:0x[0-9a-f]+|\d+)(?:\.(?:0x[0-9a-f]+|\d+))*)", host.rstrip(".")
            ):
                return None
        clean = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        if not SENSITIVE.search(unquote(clean)) and len(clean.encode()) <= 4096:
            return clean
    except (ValueError, UnicodeError):
        pass
    return None


def _answer_url(url):
    base = public_url(url)
    if not base:
        return None
    # Decode for inspection only. Re-encoding can break duplicate keys, escape
    # sequences and fragment identifiers. Bound nested escapes in redirect URLs.
    value = url
    for _ in range(4):
        if PRIVATE_PARAMETER.search(value) or SENSITIVE.search(value):
            return base
        decoded = unquote_plus(value)
        if decoded == value:
            return url
        value = decoded
    return base


def _link_target(match):
    # Keep balanced parentheses in paths while leaving Markdown delimiters outside.
    raw = match[0].rstrip(".,;:!?")
    end = len(raw)
    if raw.endswith((")", "]", "}")):
        extra = {close: raw.count(close) - raw.count(opener) for opener, close in ("()", "[]", "{}")}
        while end and extra.get(raw[end - 1], 0) > 0:
            extra[raw[end - 1]] -= 1
            end -= 1
    return raw[:end]


def _format_links(text, formatter):
    def replace(match):
        url = _link_target(match)
        return (formatter(url) or "[link withheld]") + match[0][len(url) :]

    return LINK.sub(replace, text)


def answer_targets(text):
    """Use Markdown destinations for attribution, even when the label looks like a URL."""
    for match in LINK.finditer(LINK_LABEL.sub(" ", text)):
        yield _link_target(match)


def safe_answer(text):
    return _format_links(text, _answer_url)


def safe_metadata(text):
    return _format_links(text, public_url)


def _result_text(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > 16384:
        return None
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]", value):
        return None
    probe = value
    for _ in range(4):
        if SENSITIVE.search(probe) or PRIVATE_PARAMETER.search(probe):
            return None
        decoded = unquote_plus(probe)
        if decoded == probe:
            return safe_metadata(value)[:limit]
        probe = decoded
    return None


def native_results(item, proof):
    """Only completed, qualified search items can supply result evidence."""
    raw = item.get("results")
    if not isinstance(raw, list) or not proof.get("structured_results"):
        return {}
    total = item.get("result_count", len(raw))
    if type(total) is not int or not len(raw) <= total <= 2**31 - 1:
        return {}
    results = []
    truncated = item.get("results_truncated") is True or total > 100
    for index, result in enumerate(raw[:100], 1):
        if not isinstance(result, dict) or result.get("type") != "text_result":
            continue
        position = result.get("position", index)
        if (
            type(position) is not int
            or not 0 < position <= min(100, total)
            or (results and position <= results[-1].position)
        ):
            continue
        url = result.get("url")
        if not url or _answer_url(url) != url or _result_text(url, 4096) is None:
            continue
        title = _result_text(result.get("title"), 512) if proof.get("result_titles") else None
        snippet = _result_text(result.get("snippet"), 1024) if proof.get("result_snippets") else None
        ref = _result_text(result.get("ref_id"), 129)
        rank = result.get("rank")
        results.append(
            SearchResult(
                url,
                position,
                title,
                snippet,
                ref if ref and re.fullmatch(r"[\w.:-]{1,128}", ref) else None,
                rank if type(rank) is int and 0 < rank <= 2**31 - 1 else None,
            )
        )
    return dict(native_results=results, result_count=total, results_truncated=truncated)


def expanded(db, run, after=0, limit=50):
    now = db.clock.now()
    rows = db.sql(
        """SELECT e.seq,e.observed,e.turn_id,e.action_id AS search_id,e.relation,e.rank,
                 s.id AS source_id,coalesce(d.url,s.url) AS url,
                 json_extract(v.data,'$.title') AS title, NULL AS position, NULL AS snippet,
                 NULL AS ref_id, NULL AS expires_at, json_extract(v.data,'$.provenance') AS provenance
                 FROM search_action_sources e
                 JOIN search_sources s ON s.id=e.source_id JOIN search_turns t ON t.id=e.turn_id
                 LEFT JOIN search_event_details d ON d.cid=s.cid AND d.seq=e.seq AND d.expires>?
                 LEFT JOIN events v ON v.cid=s.cid AND v.seq=e.seq
                 WHERE t.rid=? AND e.seq>?
           UNION ALL
           SELECT d.seq,v.ts,d.turn_id,d.action_id,d.relation,d.rank,d.source_id,d.url,
                  d.title,d.position,d.snippet,d.ref_id,d.expires,json_extract(v.data,'$.provenance')
                  FROM search_result_details d JOIN search_turns t ON t.id=d.turn_id
                  JOIN events v ON v.cid=d.cid AND v.seq=d.seq
                  WHERE d.expires>? AND t.rid=? AND d.seq>?
           ORDER BY 1 LIMIT ?""",
        now,
        run["id"],
        after,
        now,
        run["id"],
        after,
        limit + 1,
    ).fetchall()
    return dict(
        data=[{k: v for k, v in dict(row).items() if v is not None} for row in rows[:limit]],
        next_cursor=rows[limit - 1]["seq"] if len(rows) > limit else None,
    )


def project(db, who, event):
    """Only enrich a fresh authorized view. No queries in the public event log."""
    data = event["data"]
    sources = "search:sources:read" in who.policy.scopes
    if not sources and event["type"] not in (
        "source.mentioned",
        "citation.created",
    ):
        for key in ("url", "title", "snippet", "rank", "sources", "ref_id", "position", "source_id"):
            data.pop(key, None)
    search = db.settings.web_search
    queries = search.retain_queries and "search:queries:read" in who.policy.scopes
    urls = search.detail_retention_days and "url" in data
    if urls or (queries and data.get("search_id")):
        row = db.sql(
            "SELECT query,url FROM search_event_details WHERE cid=? AND seq=? AND expires>?",
            event["conversation_id"],
            event["id"],
            db.clock.now(),
        ).fetchone()
        if row:
            if queries and row["query"]:
                data["query"] = row["query"]
            if urls and row["url"]:
                data["url"] = row["url"]
    if sources and data.get("details") == "retained":
        row = db.sql(
            """SELECT source_id, url, title, position, rank, snippet, ref_id, expires AS expires_at
               FROM search_result_details WHERE cid=? AND seq=? AND expires>?""",
            event["conversation_id"],
            event["id"],
            db.clock.now(),
        ).fetchone()
        if row:
            data.update({k: v for k, v in dict(row).items() if v is not None})
        else:
            data["details"] = "expired"
    elif not sources and "details" in data:
        data["details"] = "restricted"


class Evidence:
    def __init__(self, db, run, strategy):
        self.db = db
        self.r = run
        self.policy = EffectiveSearchPolicy(**run["search_policy"])
        self.strategy = strategy
        self.cid = run["conversation_id"]
        self.rid = run["id"]
        self.calls = {}
        self.citations = []
        self.citation_sources = {}
        self.started = False

    def link(self, url):
        if self.db.settings.web_search.detail_retention_days:
            return _answer_url(url)
        return public_url(url)

    def terms(self, event):
        if not self.policy.retain_queries or event.get("action") != "search":
            return None
        terms = event.get("queries", [event.get("query")])
        if not isinstance(terms, list):
            return None
        sanitize = safe_answer if self.db.settings.web_search.detail_retention_days else safe_metadata
        return (
            "\n".join(
                sanitize(term)
                for term in terms[:16]
                if isinstance(term, str) and 0 < len(term) <= 1024 and not SENSITIVE.search(term)
            )
            or None
        )

    def emit(self, name, *, query=None, **data):
        url = data.get("url")
        if url:
            data["url"] = public_url(url)
            if data["url"] == url:
                url = None
        data.update(
            turn_id=self.r["search_turn"],
            output_id=self.r["output_id"],
            mode=self.policy.mode,
            adapter=self.policy.transport,
        )
        seq = self.db.event(self.cid, self.rid, name, {k: v for k, v in data.items() if v is not None})
        if (query or url) and (days := self.db.settings.search_detail_days):
            self.db.sql(
                """INSERT INTO search_event_details(cid,seq,expires,query,url,turn_id)
                   SELECT cid,seq,ts+?,?,?,? FROM events WHERE cid=? AND seq=?""",
                days * 86400,
                query,
                url,
                self.r["search_turn"],
                self.cid,
                seq,
            )
        return seq

    def begin(self, generation, continuing=False):
        if continuing and self.r.get("search_generation") == generation:
            self.started = True
            self.db.sql("UPDATE search_turns SET state='running' WHERE id=?", self.r["search_turn"])
        else:
            self.citations.clear()
            self.citation_sources.clear()
            self.r["web_search"].update(status="enabled", retrieval="unknown")
            self.r.update(search_generation=generation, search_turn=uid("research"))
            self.db.sql(
                "INSERT INTO search_turns VALUES(?,?,?,?,?,?,?,?)",
                self.r["search_turn"],
                self.rid,
                self.r["dispatch_id"],
                generation,
                None,
                encode(self.r["search_policy"]),
                "sending",
                self.db.clock.now(),
            )
            public = self.policy.public()
            public.pop("mode")
            self.emit("web_search.policy", **public)
        self.db.put_run(self.r)

    def bind(self, native):
        require(isinstance(native, str) and 0 < len(native) <= 256, 502, "turn_mismatch")
        with self.db.tx():
            if self.started:
                self.settle()
                self.begin(self.r["search_generation"])
            self.started = True
            row = self.db.sql(
                "SELECT native_turn FROM search_turns WHERE id=?", self.r["search_turn"]
            ).fetchone()
            require(row and row[0] in (None, native), 502, "turn_mismatch")
            self.db.sql(
                "UPDATE search_turns SET native_turn=?,state='running' WHERE id=?",
                native,
                self.r["search_turn"],
            )

    def reserve(self, data):
        size = self.r.get("search_bytes", 0) + len(encode(data)) + 512
        if size > MAX_BYTES:
            self.r["web_search"]["truncated"] = True
            require(
                not self.policy.include_sources,
                502,
                "search_evidence_limit",
                "Complete source data unavailable.",
            )
            return False
        self.r["search_bytes"] = size
        return True

    def result_detail(self, seq, action_id, relation, url, result=None):
        # No durable URL, title, rank, or source identifier for provider-only data.
        # Deduplicate exact targets within the run. Never link two callers' history.
        prior = self.db.sql(
            """SELECT d.source_id FROM search_result_details d JOIN search_turns t ON t.id=d.turn_id
               WHERE d.cid=? AND d.url=? AND t.rid=? AND d.expires>? LIMIT 1""",
            self.cid,
            url,
            self.rid,
            self.db.clock.now(),
        ).fetchone()
        self.db.sql(
            """INSERT INTO search_result_details
               (cid,seq,expires,turn_id,action_id,source_id,relation,url,position,rank,title,snippet,ref_id)
               SELECT cid,seq,ts+?,?,?,?,?,?,?,?,?,?,? FROM events WHERE cid=? AND seq=?""",
            self.db.settings.search_detail_days * 86400,
            self.r["search_turn"],
            action_id,
            prior[0] if prior else uid("source"),
            relation,
            url,
            result.position if result else None,
            result.rank if result else None,
            result.title if result else None,
            result.snippet if result else None,
            result.ref_id if result else None,
            self.cid,
            seq,
        )

    def discovered(self, action_id, result):
        if not self.reserve(
            [result.url, result.title, result.snippet, result.ref_id, result.position, result.rank]
        ):
            return False
        seq = self.emit(
            "source.discovered", search_id=action_id, provenance="provider_result", details="retained"
        )
        self.result_detail(seq, action_id, "discovered", result.url, result)
        return True

    def source(self, item, relation, action_id=None):
        url = self.link(item.get("url"))
        if not url:
            require(not self.policy.include_sources, 502, "search_evidence_incomplete")
            return None
        title = item.get("title")
        title = (
            safe_metadata(title[:512]) if isinstance(title, str) and not SENSITIVE.search(title) else None
        )
        rank = item.get("rank")
        rank = rank if type(rank) is int and rank > 0 else None
        if not self.reserve([url, title]):
            return None
        sid = self.db.sql(
            """INSERT INTO search_sources VALUES(?,?,?,?)
                     ON CONFLICT(cid,url) DO UPDATE SET title=coalesce(title,excluded.title) RETURNING id""",
            uid("source"),
            self.cid,
            public_url(url),
            title,
        ).fetchone()[0]
        if relation != "mentioned":
            # Public IDs group base URLs. Match citations against exact safe targets in this turn.
            fingerprint = digest(item["url"])
            known = self.citation_sources.get(url)
            if url not in self.citation_sources:
                self.citation_sources[url] = (fingerprint, sid, title)
            elif known and known[0] != fingerprint:
                self.citation_sources[url] = None
            elif known and not known[2] and title:
                self.citation_sources[url] = (fingerprint, sid, title)
        event = {
            "discovered": "source.discovered",
            "mentioned": "source.mentioned",
            "opened": "web_page.opened",
            "extracted": "web_page.extracted",
        }[relation]
        seq = self.emit(
            event,
            source_id=sid,
            search_id=action_id,
            url=url,
            title=title,
            rank=rank,
            provenance="answer_link" if relation == "mentioned" else "structured",
        )
        self.db.sql(
            "INSERT INTO search_action_sources VALUES(?,?,?,?,?,?,?)",
            self.r["search_turn"],
            action_id,
            sid,
            relation,
            rank,
            seq,
            self.db.clock.now(),
        )
        refs = self.r.setdefault("search_sources", [])
        if sid not in refs and len(refs) < 100:
            refs.append(sid)
        return dict(source_id=sid, url=url, title=title)

    def observe(self, raw):
        event = self.strategy.observe(raw)
        native = event["turn_id"]
        tid = self.r["search_turn"]
        require(
            self.db.sql("SELECT 1 FROM search_turns WHERE id=? AND native_turn=?", tid, native).fetchone(),
            502,
            "turn_mismatch",
        )
        phase = event["phase"]
        provider = event["provider_id"]
        require(
            isinstance(provider, str)
            and 0 < len(provider) <= 256
            and phase in ("started", "ended", "verified", "failed", "searching"),
            502,
            "invalid_search_event",
        )
        kind = event.get("action", "other")
        if kind not in ("search", "openPage", "findInPage"):
            kind = "other"
        with self.db.tx():
            row = self.db.sql(
                "SELECT * FROM search_actions WHERE turn_id=? AND provider_id=?", tid, provider
            ).fetchone()
            if row and (
                phase == "started"
                or row["status"] not in ("started", "searching")
                or row["status"] == phase
            ):
                return
            url = self.link(event.get("url"))
            query = self.terms(event)
            if not self.reserve([provider, kind, phase, url, query]):
                return
            now = self.db.clock.now()
            sid = row["id"] if row else uid("ws_gateway")
            start = row["started"] if row else now if phase == "started" else None
            # Arrival of item/completed alone says nothing about success. A native
            # result must belong to this turn and a matching, still-active item.
            batch = (
                event.get("native_results")
                if (
                    phase == "ended"
                    and kind == "search"
                    and start is not None
                    and row["action"] in ("other", "search")
                )
                else None
            )
            if batch is not None:
                if event["result_count"] == 0:
                    phase = "empty"
                elif batch and (self.policy.evidence or {}).get("search_retrieval_confirmation"):
                    phase = "verified"
            self.db.sql(
                """INSERT INTO search_actions VALUES(?,?,?,?,?,?,?,NULL)
                        ON CONFLICT(id) DO UPDATE SET status=excluded.status,ended=excluded.ended,
                        action=excluded.action""",
                sid,
                tid,
                provider,
                kind,
                phase,
                start,
                None if phase in ("started", "searching") else now,
            )
            previous = self.db.sql(
                """SELECT max(last_seq) FROM steering_instructions
                    WHERE rid=? AND native_turn_id=? AND status='delivered'""",
                self.rid,
                native,
            ).fetchone()[0]
            data = dict(
                search_id=sid,
                action=kind,
                query=query,
                provenance="structured",
                steering_seq=previous,
                provider_time=event.get("provider_time")
                if type(event.get("provider_time")) is int
                else None,
            )
            retain = bool(self.db.settings.web_search.detail_retention_days)
            target = url if kind in ("openPage", "findInPage") and phase == "ended" else None
            if target and retain:
                data["details"] = "retained"
            if phase in ("started", "searching"):
                self.emit("web_search." + phase, status=phase, **data)
            elif phase == "failed":
                self.emit(
                    "web_search.failed", status="failed", error="search_failed", retryable=False, **data
                )
            else:
                results = event.get("results") if phase == "verified" else None
                if not isinstance(results, list):
                    results = None
                require(
                    not self.policy.include_sources or (results is not None and len(results) <= 100),
                    502,
                    "search_evidence_incomplete",
                )
                sources = []
                if results is not None:
                    if len(results) > 100:
                        self.r["web_search"]["truncated"] = True
                    for item in results[:100]:
                        if source := self.source(item, "discovered", sid):
                            sources.append(source)
                if phase == "verified" and kind in ("openPage", "findInPage") and event.get("url"):
                    self.source(event, "opened" if kind == "openPage" else "extracted", sid)
                reported = event["result_count"] if batch is not None else None
                available = results is not None or bool(batch) or reported == 0
                returned = len(sources)
                truncated = bool(event.get("results_truncated"))
                if batch is not None:
                    if retain:
                        for result in batch:
                            if not self.discovered(sid, result):
                                truncated = True
                                break
                            returned += 1
                    if truncated:
                        self.r["web_search"]["truncated"] = True
                    data.update(
                        returned_count=returned,
                        partial=reported > len(batch) or truncated,
                        truncated=truncated,
                    )
                    if batch and not retain:
                        data["details"] = "disabled"
                    if batch:
                        data["provenance"] = "provider_result"
                retrieval = phase if phase in ("verified", "empty") else "unknown"
                if kind in ("openPage", "findInPage"):
                    data["page_access"] = retrieval
                seq = self.emit(
                    "web_search.completed",
                    status=phase,
                    retrieval=retrieval,
                    results_available=available,
                    result_count=len(results) if results is not None else reported if available else None,
                    duration_ms=round(1000 * (now - start)) if start is not None else None,
                    **data,
                )
                if target and retain:
                    self.result_detail(seq, sid, "requested", target)
                if self.policy.builtin:
                    require(phase == "verified" and kind == "search", 502, "search_evidence_incomplete")
                    action = {"type": "search"}
                    if self.policy.include_sources:
                        action["sources"] = [dict(type="url", url=s["url"]) for s in sources]
                    self.calls[sid] = dict(
                        type="web_search_call", id=sid, status="completed", action=action
                    )
            if self.policy.builtin:
                self.calls.setdefault(sid, None)
            self.r["web_search"].update(status=phase)
            self.db.put_run(self.r)

        return True

    def settle(self, interrupted=False):
        tid = self.r.get("search_turn")
        if not tid:
            return
        rows = self.db.sql("SELECT id,status,action FROM search_actions WHERE turn_id=?", tid).fetchall()
        unknown = [a["id"] for a in rows if a["status"] in ("started", "searching")]
        if interrupted and not rows:
            unknown.append(None)
        for sid in unknown:
            self.emit("web_search.unconfirmed", search_id=sid, status="uncertain")
        self.db.sql(
            "UPDATE search_actions SET status='uncertain' WHERE turn_id=? AND status IN ('started','searching')",
            tid,
        )
        self.db.sql(
            "UPDATE search_turns SET state=? WHERE id=?", "interrupted" if interrupted else "settled", tid
        )
        outcome = (
            "uncertain"
            if unknown
            else self.strategy.finalize([dict(a) for a in rows])
            if self.strategy
            else "unknown"
        )
        counts = dict(
            verified_searches=0,
            empty_searches=0,
            unknown=0,
            failed=0,
            unconfirmed=0,
            verified_pages=0,
            verified_extractions=0,
        )
        for row in rows:
            status = row["status"]
            if status == "verified":
                name = {
                    "search": "verified_searches",
                    "openPage": "verified_pages",
                    "findInPage": "verified_extractions",
                }.get(row["action"], "unknown")
            else:
                name = {"failed": "failed", "empty": "empty_searches", "ended": "unknown"}.get(
                    status, "unconfirmed"
                )
            counts[name] += 1
        self.r["web_search"].update(
            status="interrupted" if interrupted else "finished", retrieval=outcome, counts=counts
        )
        self.emit(
            "web_search.summary",
            retrieval=outcome,
            counts=counts,
            actions=len(rows),
            truncated=self.r["web_search"].get("truncated", False),
        )

    def finish(self, text, pending):
        if pending:
            self.db.sql("UPDATE search_turns SET state='waiting' WHERE id=?", self.r["search_turn"])
        seen = set()
        for url in answer_targets(text):
            if url not in seen and len(seen) < 100:
                self.source({"url": url}, "mentioned")
                seen.add(url)
        annotations = []
        for citation in self.citations[:100]:
            start, end = citation["start_index"], citation["end_index"]
            if not (
                type(start) is type(end) is int
                and 0 <= start < end <= len(text)
                and text[start:end] == citation.get("passage")
            ):
                continue
            url = self.link(citation.get("url"))
            source = self.citation_sources.get(url)
            if not source:
                continue
            fingerprint, sid, title = source
            if not title or (citation["url"] != url and digest(citation["url"]) != fingerprint):
                continue
            ann = dict(type="url_citation", start_index=start, end_index=end, url=url, title=title)
            if not self.reserve(ann):
                continue
            seq = self.emit("citation.created", source_id=sid, **ann)
            self.db.sql(
                "INSERT INTO search_citations VALUES(?,?,?,?,?,?,?,?)",
                uid("cite"),
                self.r["search_turn"],
                sid,
                self.r["output_id"],
                digest(text),
                start,
                end,
                seq,
            )
            annotations.append(ann)
        if not pending:
            self.settle()
        if self.policy.builtin:
            require(
                all(self.calls.values())
                and self.r["web_search"].get("retrieval") not in ("failed", "uncertain"),
                502,
                "search_failed",
                "Search evidence unavailable.",
            )
        return annotations

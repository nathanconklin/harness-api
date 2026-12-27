"""Search grants describe the admitted turn. Only observations establish activity."""

from dataclasses import asdict, dataclass
from typing import Protocol


@dataclass(frozen=True)
class SearchResult:
    url: str
    position: int
    title: str | None = None
    snippet: str | None = None
    ref_id: str | None = None
    rank: int | None = None


@dataclass(frozen=True)
class SearchEvidence:
    structured_results: bool = False
    result_titles: bool = False
    result_snippets: bool = False
    search_retrieval_confirmation: bool = False
    page_access_confirmation: bool = False
    page_extraction_confirmation: bool = False


@dataclass(frozen=True)
class SearchRequest:
    interface: str
    mode: str | None = None
    execution: str | None = None
    usage: str = "auto"
    explicit: bool = False
    builtin: bool = False
    include_sources: bool = False
    declarations: tuple[str, ...] = ()
    chatbot: bool = False


@dataclass(frozen=True)
class SearchCapabilities:
    qualification_id: str
    transport: str
    observability: str
    standard_calls: bool = False
    complete_sources: bool = False
    citations: bool = False
    url_open: bool = False
    url_extract: bool = False
    required_search: bool = False
    evidence: SearchEvidence = SearchEvidence()


@dataclass(frozen=True)
class EffectiveSearchPolicy:
    mode: str
    reason: str
    execution: str | None = None
    usage: str = "auto"
    observability: str = "none"
    worker_fingerprint: str = ""
    qualification_id: str = ""
    transport: str = ""
    builtin: bool = False
    include_sources: bool = False
    requested_mode: str | None = None
    retain_queries: bool = False
    evidence: dict[str, bool] | None = None

    def public(self):
        return {
            k: v
            for k, v in asdict(self).items()
            if k in ("execution", "mode", "usage", "reason", "observability", "requested_mode", "evidence")
            and (k != "evidence" or v is not None)
        }


class SearchStrategy(Protocol):
    name: str

    def capabilities(self, route, model, effort, run_mode, mode) -> SearchCapabilities | None: ...
    def prepare(self, policy: EffectiveSearchPolicy) -> str: ...
    def verify(self, driver, policy: EffectiveSearchPolicy) -> None: ...
    def observe(self, event: dict) -> dict: ...
    def finalize(self, actions: list[dict]) -> str: ...

"""Active literature discovery: interest profile -> query plan -> arXiv/OpenAlex -> PaperEntry.

Discovered papers join the email candidates before deduplication, so batch/registry
deduplication, ranking, enrichment, translation and rendering all stay shared. Each paper
carries the abstract of the very record it came from as an ``EvidenceRecord`` (identity is
inherent), kept apart from ``PaperEntry.abstract`` like any other source abstract.

Only short English keyword phrases, arXiv categories and a date window leave the machine;
the User-Agent carries no personal data. Raw API responses stay in memory. The one file this
module writes is the small query-plan cache, refreshed after ``plan_ttl_days`` and removed by
``prune_plan_cache`` once it is older than that.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import urllib.parse
import xml.etree.ElementTree as ElementTree
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Lock
from typing import Any, Callable

from .concurrency import cooperative_map
from .config import DEFAULT_CONFIG
from .dedupe import normalize_doi, normalize_title
from .enrichment import _OptionalTaskCancel
from .interests import profile_to_json
from .llm.base import LLMError, llm_time_budget
from .models import EvidenceRecord, InterestProfile, PaperEntry
from .scholarly_sources import ScholarlyClient, _clean_abstract, _from_inverted_index, _kind_for
from .telemetry import llm_operation
from .web_evidence import EvidenceUnavailable

DISCOVERY_ORIGIN = "discovery"
SOURCE_LABELS = {"arxiv": "arXiv", "openalex": "OpenAlex"}
_PLAN_VERSION = 1
_MIN_ABSTRACT_CHARS = 80
_MAX_ABSTRACT_CHARS = 12000
_ATOM = "{http://www.w3.org/2005/Atom}"
_ARXIV_NS = "{http://arxiv.org/schemas/atom}"
_ARXIV_ID = re.compile(r"arxiv\.org/abs/([^\s?#]+?)(?:v\d+)?$", re.I)
_CATEGORY = re.compile(r"^[a-z][a-z-]*(?:\.[A-Za-z-]+)?$")
_UNSAFE_QUERY_CHARS = re.compile(r"[\"'()\[\]{}:*?\\^~|&!<>=]+")
_BOOLEAN_WORDS = re.compile(r"\b(?:AND|OR|NOT|ANDNOT)\b")


@dataclass(slots=True, frozen=True)
class DiscoveryQuery:
    label: str
    phrases: tuple[str, ...]
    arxiv_categories: tuple[str, ...] = ()


@dataclass(slots=True)
class DiscoveryResult:
    entries: list[PaperEntry] = field(default_factory=list)
    # Keyed by id(entry): object identity survives metadata merges during deduplication.
    evidence: dict[int, EvidenceRecord] = field(default_factory=dict)
    queries: list[DiscoveryQuery] = field(default_factory=list)
    plan_source: str = ""  # "cache" | "llm" | "fallback" | "sample"
    fetched: int = 0
    known_removed: int = 0
    failures: Counter = field(default_factory=Counter)
    since: date | None = None
    until: date | None = None

    def evidence_for(self, entry: PaperEntry) -> EvidenceRecord | None:
        return self.evidence.get(id(entry))


# ----------------------------------------------------------------- query plan

def _plan_prompt(profile: InterestProfile, max_queries: int) -> str:
    return f"""DISCOVERY_QUERY_PLAN_JSON
You plan literature searches on arXiv and OpenAlex for the researcher profile below.
Return only one JSON object:
{{"queries": [{{"label": "short topic name", "phrases": ["exact English phrase"], "arxiv_categories": ["cond-mat.mtrl-sci"]}}]}}

Rules:
- At most {max_queries} queries. Cover high-priority topics first, then medium-priority ones; skip deprioritized topics.
- Each query targets one specific topic. "phrases" holds 1-4 alternative English phrases (1-5 words each) that
  would literally appear in matching titles or abstracts; any one phrase matching is enough.
- Prefer specific technical terms (material systems, methods, properties). Never use a phrase so generic it matches
  most of a field on its own (for example "machine learning", "materials", "simulation").
- "arxiv_categories": 0-3 valid arXiv category codes where such papers appear; use [] if unsure.
- "label" is a short Chinese or English topic name shown to the researcher.
- Plain text only: no quotes, parentheses or boolean operators inside phrases.

Researcher profile:
{profile_to_json(profile)}
"""


def _clean_phrase(value: Any) -> str:
    text = _BOOLEAN_WORDS.sub(" ", _UNSAFE_QUERY_CHARS.sub(" ", str(value or "")))
    text = re.sub(r"\s+", " ", text).strip(" -,.;")
    if not re.search(r"[A-Za-z]", text) or not text.isascii() or len(text) > 80:
        return ""
    return text


def queries_from_payload(payload: Any, max_queries: int) -> list[DiscoveryQuery]:
    items = payload.get("queries") if isinstance(payload, dict) else None
    queries: list[DiscoveryQuery] = []
    seen: set[tuple[str, ...]] = set()
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        phrases: list[str] = []
        for raw in item.get("phrases") or []:
            phrase = _clean_phrase(raw)
            if phrase and phrase.casefold() not in {p.casefold() for p in phrases}:
                phrases.append(phrase)
        phrases = phrases[:4]
        key = tuple(sorted(p.casefold() for p in phrases))
        if not phrases or key in seen:
            continue
        seen.add(key)
        categories = tuple(str(c).strip() for c in (item.get("arxiv_categories") or [])
                           if _CATEGORY.match(str(c).strip()))[:3]
        label = re.sub(r"\s+", " ", str(item.get("label") or phrases[0])).strip()[:60] or phrases[0]
        queries.append(DiscoveryQuery(label=label, phrases=tuple(phrases), arxiv_categories=categories))
        if len(queries) >= max_queries:
            break
    return queries


def fallback_queries(profile: InterestProfile, max_queries: int) -> list[DiscoveryQuery]:
    """One query per English high/medium-priority topic; no LLM needed."""
    payload = {"queries": [{"label": topic, "phrases": [topic]}
                           for topic in profile.high_priority_topics + profile.medium_priority_topics]}
    return queries_from_payload(payload, max_queries)


def _plan_key(profile: InterestProfile, max_queries: int, model_fingerprint: str) -> str:
    raw = json.dumps([_PLAN_VERSION, profile_to_json(profile), max_queries, model_fingerprint], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _queries_to_json(queries: list[DiscoveryQuery]) -> list[dict[str, Any]]:
    return [{"label": q.label, "phrases": list(q.phrases), "arxiv_categories": list(q.arxiv_categories)}
            for q in queries]


def load_or_plan_queries(profile: InterestProfile, llm: Any, *, cache_path: Path | None, max_queries: int,
                         model_fingerprint: str, ttl_days: float, now: datetime | None = None,
                         ) -> tuple[list[DiscoveryQuery], str]:
    """Return (queries, plan_source). A failed or empty LLM plan falls back to profile topics, uncached."""
    now = now or datetime.now(timezone.utc)
    key = _plan_key(profile, max_queries, model_fingerprint)
    if cache_path is not None:
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            created = datetime.fromisoformat(cached["created_at"])
            if cached.get("key") == key and timedelta(days=-1) < now - created < timedelta(days=ttl_days):
                queries = queries_from_payload({"queries": cached.get("queries")}, max_queries)
                if queries:
                    return queries, "cache"
        except (OSError, ValueError, KeyError, TypeError):
            pass
    try:
        with llm_operation("discovery_planning", 1):
            payload = llm.complete_json(_plan_prompt(profile, max_queries))
        queries = queries_from_payload(payload, max_queries)
    except LLMError:
        queries = []
    if not queries:
        return fallback_queries(profile, max_queries), "fallback"
    if cache_path is not None:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            temp = cache_path.with_name(cache_path.name + ".tmp")
            temp.write_text(json.dumps({"key": key, "created_at": now.isoformat(),
                                        "queries": _queries_to_json(queries)}, ensure_ascii=False, indent=2),
                            encoding="utf-8")
            temp.replace(cache_path)
        except OSError:
            pass
    return queries, "llm"


def prune_plan_cache(cache_path: Path, *, ttl_days: float, now: float | None = None) -> bool:
    """Delete the plan cache (and a stray temp file) once older than ttl_days. Returns True if removed."""
    import time
    cutoff = (time.time() if now is None else now) - max(0.0, ttl_days) * 86400
    removed = False
    for path in (cache_path, cache_path.with_name(cache_path.name + ".tmp")):
        try:
            if path.is_file() and not path.is_symlink() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed = removed or path == cache_path
        except OSError:
            continue
    return removed


# ----------------------------------------------------------------- search window

def read_last_success(path: Path) -> date | None:
    """Date of the last formal run whose discovery finished without source failures."""
    try:
        return date.fromisoformat(json.loads(path.read_text(encoding="utf-8"))["last_success"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def write_last_success(path: Path, day: date) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps({"last_success": day.isoformat()}), encoding="utf-8")
    temp.replace(path)


def search_window(today: date, last_success: date | None, *, lookback_days: int, overlap_days: int,
                  max_lookback_days: int) -> tuple[date, date]:
    """From the last successful run (minus an indexing overlap) to today, within bounds.

    The first run, or a state date in the future, uses ``lookback_days``. Overlap re-covers papers
    that arXiv/OpenAlex index days after submission; the registry drops ones already shown.
    """
    if last_success is None or last_success > today:
        days = lookback_days
    else:
        days = (today - last_success).days + overlap_days
    days = max(1, min(int(days), max(1, max_lookback_days)))
    return today - timedelta(days=days), today


# ----------------------------------------------------------------- sources

def _record(abstract: str, url: str, kind: str, identity: str) -> EvidenceRecord:
    return EvidenceRecord(abstract=abstract, source_url=url, source_kind=kind,
                          fetched_at=datetime.now(timezone.utc).isoformat(),
                          matched_by="discovery_record", identity=identity)


def _clean_title(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text))).strip()


def _authors(names: list[str]) -> str:
    names = [name for name in names if name]
    return ", ".join(names[:6]) + (" et al." if len(names) > 6 else "")


def _entry(title: str, url: str, *, authors: str, venue: str, doi: str, source: str,
           query: DiscoveryQuery) -> PaperEntry:
    return PaperEntry(title=title, url=url, authors=authors, venue=venue, doi=doi,
                      source_subject=f"主动检索 · {SOURCE_LABELS[source]}",
                      source_sender=f"检索主题：{query.label}", origin=DISCOVERY_ORIGIN)


def arxiv_search_url(query: DiscoveryQuery, since: date, until: date, max_results: int) -> str:
    terms = " OR ".join(f'ti:"{p}" OR abs:"{p}"' for p in query.phrases)
    parts = [f"({terms})"]
    if query.arxiv_categories:
        parts.append("(" + " OR ".join(f"cat:{c}" for c in query.arxiv_categories) + ")")
    parts.append(f"submittedDate:[{since:%Y%m%d}0000 TO {until:%Y%m%d}2359]")
    params = {"search_query": " AND ".join(parts), "start": 0, "max_results": max_results,
              "sortBy": "relevance", "sortOrder": "descending"}
    return "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(params)


def parse_arxiv_feed(text: str, query: DiscoveryQuery) -> list[tuple[PaperEntry, EvidenceRecord]]:
    if re.search(r"<!(?:DOCTYPE|ENTITY)", text[:4000], re.I):
        raise EvidenceUnavailable("invalid_response")  # never expand entities from a remote feed
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        raise EvidenceUnavailable("invalid_response") from None
    results = []
    for node in root.findall(f"{_ATOM}entry"):
        match = _ARXIV_ID.search((node.findtext(f"{_ATOM}id") or "").strip())
        if not match or "/api/errors" in (node.findtext(f"{_ATOM}id") or ""):
            continue
        arxiv_id = match.group(1)
        title = _clean_title(node.findtext(f"{_ATOM}title") or "")
        abstract = _clean_abstract(node.findtext(f"{_ATOM}summary") or "")
        if not title or not _MIN_ABSTRACT_CHARS <= len(abstract) <= _MAX_ABSTRACT_CHARS:
            continue
        category = node.find(f"{_ARXIV_NS}primary_category")
        term = category.get("term", "") if category is not None else ""
        url = f"https://arxiv.org/abs/{arxiv_id}"
        entry = _entry(title, url,
                       authors=_authors([(a.findtext(f"{_ATOM}name") or "").strip()
                                         for a in node.findall(f"{_ATOM}author")]),
                       venue=f"arXiv ({term})" if term else "arXiv",
                       doi=normalize_doi(node.findtext(f"{_ARXIV_NS}doi") or ""), source="arxiv", query=query)
        results.append((entry, _record(abstract, url, "preprint_abstract", f"arxiv:{arxiv_id}")))
    return results


def openalex_search_url(query: DiscoveryQuery, since: date, until: date, max_results: int) -> str:
    params = {
        "search": " OR ".join(f'"{p}"' for p in query.phrases),
        "filter": (f"from_publication_date:{since.isoformat()},to_publication_date:{until.isoformat()},"
                   "has_abstract:true,type:article|preprint|letter|review"),
        "sort": "relevance_score:desc",
        "per-page": max_results,
        "select": "id,doi,title,publication_date,type,primary_location,authorships,abstract_inverted_index",
    }
    return "https://api.openalex.org/works?" + urllib.parse.urlencode(params)


def parse_openalex_results(payload: Any, query: DiscoveryQuery) -> list[tuple[PaperEntry, EvidenceRecord]]:
    results = []
    for work in (payload or {}).get("results", []) if isinstance(payload, dict) else []:
        if not isinstance(work, dict):
            continue
        doi = normalize_doi(str(work.get("doi") or ""))
        title = _clean_title(str(work.get("title") or ""))
        abstract = _clean_abstract(_from_inverted_index(work.get("abstract_inverted_index")))
        if not doi or not title or not _MIN_ABSTRACT_CHARS <= len(abstract) <= _MAX_ABSTRACT_CHARS:
            continue  # a DOI anchors identity; records without one are skipped
        location = work.get("primary_location") if isinstance(work.get("primary_location"), dict) else {}
        source = location.get("source") if isinstance(location.get("source"), dict) else {}
        names = [str(((item or {}).get("author") or {}).get("display_name") or "").strip()
                 for item in work.get("authorships") or [] if isinstance(item, dict)]
        url = "https://doi.org/" + doi
        entry = _entry(title, url, authors=_authors(names), venue=str(source.get("display_name") or ""),
                       doi=doi, source="openalex", query=query)
        results.append((entry, _record(abstract, url, _kind_for(doi, str(work.get("type", ""))), doi)))
    return results


# ----------------------------------------------------------------- orchestration

def _identity_keys(entry: PaperEntry, evidence: EvidenceRecord) -> set[str]:
    keys = {"t:" + normalize_title(entry.title), "i:" + evidence.identity.casefold()}
    if entry.doi:
        keys.add("d:" + normalize_doi(entry.doi))
    return {key for key in keys if len(key) > 3}


def _interleave(lists: list[list[Any]]) -> list[Any]:
    """Round-robin by rank so every query and source contributes its best results first."""
    merged = []
    for rank in range(max((len(items) for items in lists), default=0)):
        merged.extend(items[rank] for items in lists if rank < len(items))
    return merged


def discover_papers(profile: InterestProfile, llm: Any, config: dict[str, Any], *, base_dir: Path,
                    model_fingerprint: str, today: date, is_known: Callable[[PaperEntry], bool] | None = None,
                    client: ScholarlyClient | None = None, metrics: Any = None,
                    cancel_event: Event | None = None, detail: Callable[[str], None] | None = None,
                    sample_mode: bool = False) -> DiscoveryResult:
    """Return at most ``discovery.max_papers`` new papers. Source failures are counted, not raised."""
    options = {**DEFAULT_CONFIG["discovery"], **(config.get("discovery") or {})}
    max_papers = max(0, int(options["max_papers"]))
    max_queries = max(1, int(options["max_queries"]))
    per_query = max(1, min(100, int(options["per_query_results"])))
    # A failing optional search must not set the run-wide cancel flag; user cancellation still propagates.
    cancel = _OptionalTaskCancel(cancel_event if cancel_event is not None else Event())
    result = DiscoveryResult()
    failure_lock = Lock()

    def log(message: str) -> None:
        if detail:
            detail(message)

    if sample_mode:
        from .sample_data import sample_discovery_records
        found = [sample_discovery_records()]
        result.queries, result.plan_source = fallback_queries(profile, max_queries), "sample"
    else:
        cache_path = Path(options["plan_cache_path"])
        cache_path = cache_path if cache_path.is_absolute() else base_dir / cache_path
        result.queries, result.plan_source = load_or_plan_queries(
            profile, llm, cache_path=cache_path, max_queries=max_queries,
            model_fingerprint=model_fingerprint, ttl_days=float(options["plan_ttl_days"]))
        log(f"主动检索计划（{result.plan_source}）：{len(result.queries)} 组，"
            + "；".join(q.label for q in result.queries))
        sources = [s for s in options["sources"] if s in SOURCE_LABELS]
        if not result.queries or not sources or max_papers == 0:
            return result
        client = client or ScholarlyClient(metrics=metrics, timeout_seconds=float(options["timeout_seconds"]),
                                           max_requests=int(options["max_requests"]))
        state_path = Path(options["state_path"])
        state_path = state_path if state_path.is_absolute() else base_dir / state_path
        since, until = search_window(today, read_last_success(state_path),
                                     lookback_days=int(options["lookback_days"]),
                                     overlap_days=max(0, int(options["overlap_days"])),
                                     max_lookback_days=int(options["max_lookback_days"]))
        result.since, result.until = since, until
        log(f"主动检索时间窗：{since.isoformat()} 至 {until.isoformat()}")

        def run_source(source: str) -> list[list[tuple[PaperEntry, EvidenceRecord]]]:
            lists = []
            for query in result.queries:
                if cancel.is_set():
                    raise KeyboardInterrupt
                try:
                    if source == "arxiv":
                        text = client.get_text(arxiv_search_url(query, since, until, per_query))
                        lists.append(parse_arxiv_feed(text or "", query) if text else [])
                    else:
                        payload = client.get_json(openalex_search_url(query, since, until, per_query))
                        lists.append(parse_openalex_results(payload, query))
                except EvidenceUnavailable as exc:
                    with failure_lock:
                        result.failures[f"{source}:{exc.code}"] += 1
                    lists.append([])
                    if exc.code in {"budget_exhausted", "request_limit"}:
                        break
            return lists

        with llm_time_budget(float(options["budget_seconds"])):
            per_source = cooperative_map(run_source, sources, max_workers=len(sources),
                                         thread_name_prefix="discovery", cancel_event=cancel)
        # Query-major order so one source never crowds out the other.
        found = [lists[index] for index in range(len(result.queries)) for lists in per_source if index < len(lists)]

    seen: set[str] = set()
    for entry, evidence in _interleave(found):
        result.fetched += 1
        keys = _identity_keys(entry, evidence)
        if keys & seen:
            continue
        seen |= keys
        if is_known is not None and is_known(entry):
            result.known_removed += 1
            continue
        if len(result.entries) < max_papers:
            result.entries.append(entry)
            result.evidence[id(entry)] = evidence
    if result.failures:
        log("主动检索部分来源失败：" + "，".join(f"{k}×{v}" for k, v in sorted(result.failures.items())))
    return result

from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from literature_digest import cli, discovery
from literature_digest.discovery import (
    DiscoveryQuery,
    arxiv_search_url,
    discover_papers,
    fallback_queries,
    load_or_plan_queries,
    openalex_search_url,
    parse_arxiv_feed,
    parse_openalex_results,
    prune_plan_cache,
    queries_from_payload,
    read_last_success,
    search_window,
    write_last_success,
)
from literature_digest.enrichment import enrich_ranked_papers
from literature_digest.llm.base import LLMError
from literature_digest.llm.offline_stub import OfflineStubClient
from literature_digest.models import EvidenceRecord, InterestProfile, PaperEntry, RankedPaper
from literature_digest.sample_data import sample_emails
from literature_digest.web_evidence import EvidenceUnavailable

ABSTRACT = ("We compute the lattice thermal conductivity of two-dimensional covalent organic frameworks "
            "with machine-learning interatomic potentials and analyse phonon lifetimes in detail.")
PROFILE = InterestProfile(high_priority_topics=["COF thermal transport", "热输运"],
                          medium_priority_topics=["machine-learning interatomic potentials"])


def _atom(*papers: tuple[str, str, str]) -> str:
    entries = "".join(
        f"""<entry><id>http://arxiv.org/abs/{arxiv_id}v2</id><title>{title}</title>
        <summary>{abstract}</summary><author><name>Ada Author</name></author>
        <arxiv:primary_category term="cond-mat.mtrl-sci"/></entry>"""
        for arxiv_id, title, abstract in papers)
    return ('<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom" '
            f'xmlns:arxiv="http://arxiv.org/schemas/atom">{entries}</feed>')


def _openalex(*papers: tuple[str, str]) -> dict:
    return {"results": [
        {"doi": f"https://doi.org/{doi}", "title": title, "type": "article",
         "primary_location": {"source": {"display_name": "Journal of Frameworks"}},
         "authorships": [{"author": {"display_name": "Bo Writer"}}],
         "abstract_inverted_index": {word: [index] for index, word in enumerate(ABSTRACT.split())}}
        for doi, title in papers]}


class FakeClient:
    def __init__(self, feed: str = "", payload: dict | None = None, error: Exception | None = None):
        self.feed, self.payload, self.error = feed, payload or {"results": []}, error
        self.urls: list[str] = []

    def get_text(self, url, accept="application/atom+xml"):
        self.urls.append(url)
        if self.error:
            raise self.error
        return self.feed

    def get_json(self, url):
        self.urls.append(url)
        return self.payload


class CountingLLM:
    def __init__(self, payload=None, error=None):
        self.calls, self.payload, self.error = 0, payload, error

    def complete_json(self, prompt):
        assert "DISCOVERY_QUERY_PLAN_JSON" in prompt
        self.calls += 1
        if self.error:
            raise self.error
        return self.payload


# ----------------------------------------------------------------- planning

def test_query_payload_is_sanitized_bounded_and_deduplicated():
    payload = {"queries": [
        {"label": "COF 热输运", "phrases": ['"COF" AND (thermal)', "热导率", "x" * 90],
         "arxiv_categories": ["cond-mat.mtrl-sci", "bad category!", "physics.comp-ph"]},
        {"label": "dup", "phrases": ["cof thermal"]},
        {"label": "", "phrases": ["phonon transport"]},
        {"label": "extra", "phrases": ["never reached"]},
    ]}
    queries = queries_from_payload(payload, max_queries=2)
    assert queries == [
        DiscoveryQuery("COF 热输运", ("COF thermal",), ("cond-mat.mtrl-sci", "physics.comp-ph")),
        DiscoveryQuery("phonon transport", ("phonon transport",), ()),
    ]


def test_fallback_queries_use_english_profile_topics_only():
    assert [q.phrases for q in fallback_queries(PROFILE, 5)] == [
        ("COF thermal transport",), ("machine-learning interatomic potentials",)]


def test_plan_is_cached_per_profile_and_refreshed_after_ttl(tmp_path):
    cache = tmp_path / "plan.json"
    llm = CountingLLM({"queries": [{"label": "A", "phrases": ["covalent organic framework"]}]})
    first = load_or_plan_queries(PROFILE, llm, cache_path=cache, max_queries=4, model_fingerprint="m", ttl_days=14)
    second = load_or_plan_queries(PROFILE, llm, cache_path=cache, max_queries=4, model_fingerprint="m", ttl_days=14)
    assert first[1] == "llm" and second[1] == "cache" and first[0] == second[0] and llm.calls == 1
    later = datetime.now(timezone.utc) + timedelta(days=15)
    assert load_or_plan_queries(PROFILE, llm, cache_path=cache, max_queries=4, model_fingerprint="m",
                                ttl_days=14, now=later)[1] == "llm"
    other_profile = InterestProfile(high_priority_topics=["perovskite solar cells"])
    load_or_plan_queries(other_profile, llm, cache_path=cache, max_queries=4, model_fingerprint="m", ttl_days=14)
    assert llm.calls == 3


def test_failed_plan_falls_back_without_writing_cache(tmp_path):
    cache = tmp_path / "plan.json"
    queries, source = load_or_plan_queries(PROFILE, CountingLLM(error=LLMError("x", code="timeout")),
                                           cache_path=cache, max_queries=4, model_fingerprint="m", ttl_days=14)
    assert source == "fallback" and queries and not cache.exists()


def test_prune_plan_cache_removes_only_expired_files(tmp_path):
    cache = tmp_path / "plan.json"
    cache.write_text("{}")
    assert not prune_plan_cache(cache, ttl_days=14)
    old = time.time() - 15 * 86400
    os.utime(cache, (old, old))
    assert prune_plan_cache(cache, ttl_days=14) and not cache.exists()
    assert not prune_plan_cache(tmp_path / "missing.json", ttl_days=14)


# ----------------------------------------------------------------- window

@pytest.mark.parametrize("last, expected_since", [
    (None, date(2026, 11, 27)),                 # first run: lookback_days
    (date(2026, 12, 3), date(2026, 11, 30)),    # ran yesterday: 1 day + 3 overlap
    (date(2026, 11, 20), date(2026, 11, 17)),   # two weeks ago
    (date(2026, 6, 1), date(2026, 10, 5)),      # long pause: capped at 60 days
    (date(2026, 12, 9), date(2026, 11, 27)),    # state in the future: treated as missing
])
def test_search_window_starts_at_last_successful_run(last, expected_since):
    since, until = search_window(date(2026, 12, 4), last, lookback_days=7, overlap_days=3, max_lookback_days=60)
    assert (since, until) == (expected_since, date(2026, 12, 4))


def test_last_success_state_round_trip_and_bad_files(tmp_path):
    path = tmp_path / "state.json"
    assert read_last_success(path) is None
    write_last_success(path, date(2026, 12, 4))
    assert read_last_success(path) == date(2026, 12, 4)
    path.write_text("not json")
    assert read_last_success(path) is None


def test_discovery_uses_window_from_state_file(tmp_path):
    write_last_success(tmp_path / "state.json", date(2026, 11, 20))
    client = FakeClient(_atom())
    result = discover_papers(PROFILE, CountingLLM({"queries": [{"label": "a", "phrases": ["a b"]}]}),
                             _config(tmp_path, sources=["arxiv"], state_path=str(tmp_path / "state.json")),
                             base_dir=tmp_path, model_fingerprint="m", today=date(2026, 12, 4), client=client)
    assert (result.since, result.until) == (date(2026, 11, 17), date(2026, 12, 4))
    assert "submittedDate%3A%5B202611170000+TO+202612042359%5D" in client.urls[0]


# ----------------------------------------------------------------- sources

def test_search_urls_carry_only_phrases_categories_and_dates():
    query = DiscoveryQuery("COF", ("covalent organic framework", "COF"), ("cond-mat.mtrl-sci",))
    arxiv = parse_qs(urlsplit(arxiv_search_url(query, date(2026, 11, 27), date(2026, 12, 4), 20)).query)
    assert arxiv["search_query"] == ['(ti:"covalent organic framework" OR abs:"covalent organic framework" OR '
                                     'ti:"COF" OR abs:"COF") AND (cat:cond-mat.mtrl-sci) AND '
                                     'submittedDate:[202611270000 TO 202612042359]']
    assert arxiv["max_results"] == ["20"] and arxiv["sortBy"] == ["relevance"]
    openalex = parse_qs(urlsplit(openalex_search_url(query, date(2026, 11, 27), date(2026, 12, 4), 20)).query)
    assert openalex["search"] == ['"covalent organic framework" OR "COF"']
    assert "from_publication_date:2026-11-27,to_publication_date:2026-12-04" in openalex["filter"][0]
    assert "has_abstract:true" in openalex["filter"][0]


def test_arxiv_feed_parsing_strips_versions_and_skips_unusable_entries():
    query = DiscoveryQuery("COF", ("COF",))
    feed = _atom(("2612.00011", "A  COF\n paper", ABSTRACT), ("2612.00012", "Too short", "tiny"))
    feed = feed.replace("</feed>", "<entry><id>http://arxiv.org/api/errors#bad</id><title>Error</title>"
                        f"<summary>{ABSTRACT}</summary></entry></feed>")
    [(entry, evidence)] = parse_arxiv_feed(feed, query)
    assert entry.title == "A COF paper" and entry.url == "https://arxiv.org/abs/2612.00011"
    assert entry.origin == "discovery" and entry.abstract == "" and entry.venue == "arXiv (cond-mat.mtrl-sci)"
    assert entry.source_subject == "主动检索 · arXiv" and entry.source_sender == "检索主题：COF"
    assert evidence.source_kind == "preprint_abstract" and evidence.identity == "arxiv:2612.00011"
    assert evidence.source_url == entry.url and evidence.abstract == ABSTRACT


def test_arxiv_feed_with_entity_declarations_is_rejected():
    with pytest.raises(EvidenceUnavailable):
        parse_arxiv_feed('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><feed/>', DiscoveryQuery("a", ("a",)))


def test_openalex_results_require_doi_and_rebuild_abstract():
    payload = _openalex(("10.1000/ABC", "<i>Framework</i> phonons"))
    payload["results"].append({"title": "No DOI", "abstract_inverted_index": {"x": [0]}})
    [(entry, evidence)] = parse_openalex_results(payload, DiscoveryQuery("COF", ("COF",)))
    assert entry.title == "Framework phonons" and entry.doi == "10.1000/abc"
    assert entry.url == evidence.source_url == "https://doi.org/10.1000/abc"
    assert evidence.abstract == ABSTRACT and evidence.source_kind == "publisher_abstract"


# ----------------------------------------------------------------- orchestration

def _config(tmp_path, **overrides):
    options = {"enabled": True, "plan_cache_path": str(tmp_path / "plan.json"), **overrides}
    return {"discovery": options}


def test_discovery_interleaves_sources_dedupes_filters_known_and_caps(tmp_path):
    feed = _atom(("2612.00001", "Shared title on framework phonons", ABSTRACT),
                 ("2612.00002", "Known paper", ABSTRACT), ("2612.00003", "Third arXiv paper", ABSTRACT))
    client = FakeClient(feed, _openalex(("10.1000/x", "Shared title on framework phonons"), ("10.1000/y", "Journal only")))
    llm = CountingLLM({"queries": [{"label": "COF", "phrases": ["COF"]}]})
    result = discover_papers(PROFILE, llm, _config(tmp_path, max_papers=3), base_dir=tmp_path,
                             model_fingerprint="m", today=date(2026, 12, 4), client=client,
                             is_known=lambda entry: entry.title == "Known paper")
    assert [entry.title for entry in result.entries] == [
        "Shared title on framework phonons", "Journal only", "Third arXiv paper"]
    assert result.known_removed == 1 and result.fetched == 5 and result.plan_source == "llm"
    assert all(result.evidence_for(entry) is not None for entry in result.entries)
    assert len(client.urls) == 2


def test_source_failures_are_counted_not_raised(tmp_path):
    client = FakeClient(error=EvidenceUnavailable("timeout"), payload=_openalex(("10.1000/y", "Journal only")))
    result = discover_papers(PROFILE, CountingLLM({"queries": [{"label": "a", "phrases": ["a b"]},
                                                               {"label": "c", "phrases": ["c d"]}]}),
                             _config(tmp_path), base_dir=tmp_path, model_fingerprint="m",
                             today=date(2026, 12, 4), client=client)
    assert [entry.title for entry in result.entries] == ["Journal only"]
    assert result.failures == {"arxiv:timeout": 2}


def test_request_limit_stops_a_source_early(tmp_path):
    client = FakeClient(error=EvidenceUnavailable("request_limit"))
    result = discover_papers(PROFILE, CountingLLM({"queries": [{"label": "a", "phrases": ["a b"]},
                                                               {"label": "c", "phrases": ["c d"]}]}),
                             _config(tmp_path, sources=["arxiv"]), base_dir=tmp_path, model_fingerprint="m",
                             today=date(2026, 12, 4), client=client)
    assert result.failures == {"arxiv:request_limit": 1} and len(client.urls) == 1


def test_enrichment_skips_papers_that_already_carry_a_source_abstract(tmp_path):
    evidence = EvidenceRecord(ABSTRACT, "https://arxiv.org/abs/1", "preprint_abstract", "now", "discovery_record", "a")
    paper = RankedPaper(PaperEntry(title="T"), "high", 0.9, "", "", "", evidence=evidence)

    class Unused:
        def __getattr__(self, name):
            raise AssertionError("no lookup expected")

    assert enrich_ranked_papers([paper], PROFILE, None, {}, base_dir=tmp_path, client=Unused(),
                                metadata_client=Unused()) == [paper]


# ----------------------------------------------------------------- CLI

def _write_config(tmp_path, *, discovery_options=None) -> str:
    config = {
        "gmail": {"credentials_path": "credentials.json", "mark_as_read": False},
        "research_interests": {"path": "research_interests.md", "cache_path": "data/cache/interests.json"},
        "parsing": {"llm_structure_non_scholar": False},
        "deduplication": {"registry_path": "data/paper_registry.json", "bootstrap_from_outputs": False},
        "digest": {"output_dir": "outputs", "output_formats": ["md", "html"], "overwrite_existing": True},
        "progress": {"enabled": False},
        "performance": {"parsing_max_workers": 1, "ranking_max_workers": 1, "ranking_batch_size": 20},
        "discovery": {"enabled": True, **(discovery_options or {})},
    }
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (tmp_path / "credentials.json").write_text("{}", encoding="utf-8")
    (tmp_path / "research_interests.md").write_text("COF thermal transport", encoding="utf-8")
    return str(tmp_path / "config.json")


def _patch(monkeypatch, client, emails=None):
    def fake_fetch(self, max_results):
        self.last_result_size_estimate = len(emails if emails is not None else sample_emails()[:1])
        return emails if emails is not None else sample_emails()[:1]

    monkeypatch.setattr(cli.GmailClient, "fetch_unread_emails", fake_fetch)
    monkeypatch.setattr(cli, "build_llm_client", lambda config, sample_mode, metrics: OfflineStubClient())
    monkeypatch.setattr(discovery, "ScholarlyClient", lambda **kwargs: client)


def _arxiv_client():
    return FakeClient(_atom(("2612.00021", "Phonon transport in COF nanosheets", ABSTRACT),
                            ("2612.00022", "Penta COF thermal conductivity", ABSTRACT)))


def test_cli_ranks_discovered_papers_with_email_papers_and_records_them(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_path = _write_config(tmp_path)
    _patch(monkeypatch, _arxiv_client())

    assert cli.main(["--config", config_path, "--no-dry-run", "--date", "2026-12-03", "--quiet"]) == 0
    markdown = (tmp_path / "outputs" / "2026-12-03-digest.md").read_text(encoding="utf-8")
    html = (tmp_path / "outputs" / "2026-12-03-digest.html").read_text(encoding="utf-8")
    assert "- 主动检索新论文：2" in markdown
    assert "来源：主动检索 · arXiv（检索主题：COF thermal transport）" in markdown
    assert "摘要来源：[原始摘要](<https://arxiv.org/abs/2612.00021>)" in markdown
    assert "来源邮件：Google Scholar Alert" in markdown  # email papers keep their source line
    assert "主动检索 2 篇" in html and "来源：主动检索 · arXiv" in html
    registry = json.loads((tmp_path / "data" / "paper_registry.json").read_text(encoding="utf-8"))
    assert len(registry["papers"]) == 4
    assert (tmp_path / "data" / "cache" / "discovery_plan.json").exists()
    assert read_last_success(tmp_path / "data" / "discovery_state.json") == date(2026, 12, 3)

    # The next day the same search returns only known papers: nothing is shown twice.
    assert cli.main(["--config", config_path, "--no-dry-run", "--date", "2026-12-04", "--quiet"]) == 0
    second = (tmp_path / "outputs" / "2026-12-04-digest.md").read_text(encoding="utf-8")
    assert "主动检索" not in second


def test_cli_without_email_still_reports_discovered_papers(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_path = _write_config(tmp_path)
    _patch(monkeypatch, _arxiv_client(), emails=[])
    monkeypatch.setattr(cli.GmailClient, "mark_as_read",
                        lambda self, ids: (_ for _ in ()).throw(AssertionError("no mail to mark")))
    assert cli.main(["--config", config_path, "--no-dry-run", "--date", "2026-12-03", "--quiet"]) == 0
    markdown = (tmp_path / "outputs" / "2026-12-03-digest.md").read_text(encoding="utf-8")
    assert "- 主动检索新论文：2" in markdown and "- 邮件读取数：0" in markdown


def test_cli_without_email_or_new_papers_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_path = _write_config(tmp_path)
    _patch(monkeypatch, FakeClient(_atom()), emails=[])
    assert cli.main(["--config", config_path, "--dry-run", "--date", "2026-12-03"]) == 0
    assert "没有新的邮件或主动检索论文" in next((tmp_path / "logs").glob("digest-*.log")).read_text()
    assert not (tmp_path / "outputs").exists()


def test_cli_discovery_crash_keeps_email_processing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_path = _write_config(tmp_path, discovery_options={"sources": ["arxiv"]})
    _patch(monkeypatch, FakeClient(error=RuntimeError("boom")))
    assert cli.main(["--config", config_path, "--no-dry-run", "--date", "2026-12-03", "--quiet"]) == 0
    markdown = (tmp_path / "outputs" / "2026-12-03-digest.md").read_text(encoding="utf-8")
    assert "本次主动检索未完成，日报仅包含邮件论文。" in markdown
    assert "来源邮件：Google Scholar Alert" in markdown
    registry = json.loads((tmp_path / "data" / "paper_registry.json").read_text(encoding="utf-8"))
    assert len(registry["papers"]) == 2  # core processing succeeded, so the registry still advances
    assert not (tmp_path / "data" / "discovery_state.json").exists()  # the window is searched again


def test_partial_source_failure_or_dry_run_keeps_previous_window(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_path = _write_config(tmp_path, discovery_options={"sources": ["arxiv"]})
    state = tmp_path / "data" / "discovery_state.json"
    write_last_success(state, date(2026, 11, 20))
    _patch(monkeypatch, FakeClient(error=EvidenceUnavailable("timeout")))
    assert cli.main(["--config", config_path, "--no-dry-run", "--date", "2026-12-03", "--quiet"]) == 0
    assert read_last_success(state) == date(2026, 11, 20)
    _patch(monkeypatch, _arxiv_client())
    assert cli.main(["--config", config_path, "--dry-run", "--date", "2026-12-04", "--quiet"]) == 0
    assert read_last_success(state) == date(2026, 11, 20)


def test_sample_mode_uses_offline_discovery_records(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config_path = _write_config(tmp_path)
    monkeypatch.setattr(discovery, "ScholarlyClient",
                        lambda **kwargs: (_ for _ in ()).throw(AssertionError("sample must stay offline")))
    assert cli.main(["--config", config_path, "--sample", "--date", "2026-12-03", "--quiet"]) == 0
    markdown = (tmp_path / "outputs" / "2026-12-03-digest.md").read_text(encoding="utf-8")
    assert "来源：主动检索 · arXiv" in markdown and "- 主动检索新论文：2" in markdown
    assert not (tmp_path / "data" / "cache" / "discovery_plan.json").exists()

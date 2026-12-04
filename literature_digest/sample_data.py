from __future__ import annotations

from datetime import datetime, timezone

from .models import EmailMessage


def sample_emails() -> list[EmailMessage]:
    return [
        EmailMessage(
            id="sample-scholar-1",
            thread_id="sample-thread-1",
            subject="Google Scholar Alert - pentagonal COF thermal conductivity",
            sender="Google Scholar Alerts <scholaralerts-noreply@google.com>",
            date=datetime.now(timezone.utc),
            html="""
            <html><body>
              <h2>Google Scholar Alert</h2>
              <a href="https://example.org/penta-cof-nanotube-thermal">
                Machine-learning interatomic potentials for thermal transport in pentagonal COF nanotubes
              </a>
              <p>Authors A, B - Journal of Computational Materials, 2026</p>
              <p>This work studies phonon transport and thermal conductivity in framework nanotubes.</p>
              <a href="https://example.org/general-catalysis">
                High-throughput catalyst screening with graph neural networks
              </a>
              <p>Computational discovery of catalysts with AI models.</p>
            </body></html>
            """,
            text="",
            snippet="Scholar alert with two papers.",
        ),
        EmailMessage(
            id="sample-toc-1",
            thread_id="sample-thread-2",
            subject="Journal TOC: Computational Materials Research",
            sender="alerts@journal.example",
            date=datetime.now(timezone.utc),
            html="""
            <html><body>
              <h1>Table of Contents</h1>
              <a href="https://doi.org/10.1234/example.2026.001">
                Phonon-limited thermal conductivity in low-dimensional framework materials
              </a>
              <p>10.1234/example.2026.001</p>
              <a href="https://doi.org/10.1234/example.2026.002">
                Long-term clinical outcomes of statin therapy in elderly patients
              </a>
              <p>10.1234/example.2026.002</p>
            </body></html>
            """,
            text="",
            snippet="New issue table of contents.",
        ),
        EmailMessage(
            id="sample-promo-1",
            thread_id="sample-thread-3",
            subject="Limited time discount on lab software",
            sender="Marketing <promo@example.com>",
            date=datetime.now(timezone.utc),
            html="<html><body>Sale offer discount coupon. Unsubscribe here.</body></html>",
            text="Sale offer discount coupon. Unsubscribe here.",
            snippet="Discount offer.",
        ),
    ]


def sample_discovery_records():
    """Offline stand-in for arXiv/OpenAlex results, used only by sample runs (no network)."""
    from .discovery import DiscoveryQuery, _entry, _record

    query = DiscoveryQuery(label="COF thermal transport", phrases=("covalent organic framework thermal conductivity",))
    papers = [
        ("Anisotropic phonon thermal conductivity of two-dimensional covalent organic frameworks "
         "from neural evolution potentials", "2612.00001",
         "We train neural evolution potentials for a family of two-dimensional covalent organic frameworks and "
         "compute their in-plane and cross-plane lattice thermal conductivity with homogeneous non-equilibrium "
         "molecular dynamics, relating phonon lifetimes to linker flexibility and stacking order."),
        ("A benchmark of foundation interatomic potentials for porous framework materials", "2612.00002",
         "We benchmark universal machine-learning interatomic potentials on metal-organic and covalent organic "
         "frameworks, comparing lattice parameters, phonon spectra and adsorption energies against density "
         "functional theory, and identify failure modes for flexible linkers."),
    ]
    records = []
    for title, arxiv_id, abstract in papers:
        url = f"https://arxiv.org/abs/{arxiv_id}"
        entry = _entry(title, url, authors="Sample A, Sample B", venue="arXiv (cond-mat.mtrl-sci)", doi="",
                       source="arxiv", query=query)
        records.append((entry, _record(abstract, url, "preprint_abstract", f"arxiv:{arxiv_id}")))
    return records

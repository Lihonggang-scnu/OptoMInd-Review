"""Offline article-link and original-PDF identity regressions."""
from __future__ import annotations

import time

import pytest

from optomind_research.runtime.upgrade3 import material_acquisition as material

fitz = pytest.importorskip("fitz")
TITLE = "Planar Photonics with Metasurfaces"
OTHER_TITLE = "Accessibility Guidelines for Authors"


def _pdf(title, *, cover=False, uniform=False, body=""):
    with fitz.open() as document:
        document.set_metadata({"title": title})
        if cover:
            page = document.new_page()
            page.insert_text((40, 60), "Publisher repository cover sheet", fontsize=20)
            page.insert_textbox((40, 100, 560, 700), "Repository information. " * 25, fontsize=10)
        page = document.new_page()
        page.insert_text((40, 60), title, fontsize=10 if uniform else 20)
        page.insert_textbox((40, 100, 560, 700), body or "This is the document body with readable paragraphs and methods. " * 25, fontsize=10)
        return document.tobytes()


def _acquirer(tmp_path, monkeypatch, payloads, *, docling=None):
    monkeypatch.setattr(material.MaterialAcquirer, "_load_default_providers", lambda self: None)
    monkeypatch.setattr(material.MaterialAcquirer, "resolve_identity", lambda self, record, **kwargs: self._record_identity(record))
    monkeypatch.setattr(material.MaterialAcquirer, "_europepmc_routes", lambda *args: ([], ""))
    calls = []
    def transport(url, **kwargs):
        calls.append(url)
        assert url in payloads, f"Unexpected network request: {url}"
        return 200, {}, payloads[url]
    acquirer = material.MaterialAcquirer(tmp_path / "snapshots",
        config=material.AcquisitionConfig(cache_root=tmp_path / "cache", rescue_enabled=False, max_retries=0,
            docling_primary=docling is not None),
        providers={"grobid": None, "docling": docling}, transport=transport)
    return acquirer, calls


def test_article_links_rank_metadata_and_keep_dynamic_download_in_article_header():
    navigation = "".join(f'<a href="/help{i}.pdf">PDF help</a>' for i in range(15))
    page = f'''<html><body><nav>{navigation}</nav>
      <header><a href="/viewcontent.cgi?article=9&amp;context=repo">Download article</a></header>
      <main><a href="/download/9">Download</a></main>
      <footer><a href="/authors.pdf">Authors PDF</a></footer>
      <div class="site-footer"><a href="/guidelines.pdf">PDF</a></div>
      <meta name="citation_pdf_url" content="/primary.pdf"></body></html>'''.encode()
    links = material._html_discovered_links(page, "https://example.test/landing")
    assert [row["url"] for row in links] == ["https://example.test/primary.pdf", "https://example.test/download/9", "https://example.test/viewcontent.cgi?article=9&context=repo"]
    assert all(row["kind"] == "pdf" for row in links)


@pytest.mark.parametrize("docling", [False, True])
def test_wrong_pdf_rejected_despite_requested_title_projection(tmp_path, monkeypatch, docling):
    class SyntheticParser:
        def prepare_document(self, data, **kwargs):
            return {"data": f'<article><front><article-meta><title-group><article-title>{kwargs["title"]}</article-title></title-group></article-meta></front><body><p>Projected body text.</p></body></article>'.encode(), "additional_sources": []}
    acquirer, _ = _acquirer(tmp_path, monkeypatch, {"https://example.test/wrong.pdf": _pdf(OTHER_TITLE,
        body=f'References include {TITLE} doi:10.1234/target. ' * 20)}, docling=SyntheticParser() if docling else None)
    identity = material.IdentityResolution(canonical_paper_id="target", title=TITLE, doi="10.1234/target")
    route = acquirer._html_link_routes(material._Route("html", "https://example.test/landing", "html", "record", {}, 90),
        {"discovered_links": [{"url": "https://example.test/wrong.pdf", "kind": "pdf"}]}, identity)[0]
    assert route.metadata["identity_source_required"] is True
    artifact, audit, _ = acquirer._route_attempt(route, identity, time.monotonic() + 30)
    assert artifact is None
    assert audit["reason"] == "pdf_identity_mismatch"


def test_wrong_candidate_continues_to_matching_no_doi_pdf_after_cover(tmp_path, monkeypatch):
    landing = b'''<html><body><meta name="citation_pdf_url" content="/wrong.pdf">
      <article><a href="/viewcontent.cgi?article=9">Download article</a></article></body></html>'''
    acquirer, calls = _acquirer(tmp_path, monkeypatch, {"https://example.test/landing": landing,
        "https://example.test/wrong.pdf": _pdf(OTHER_TITLE),
        "https://example.test/viewcontent.cgi?article=9": _pdf(TITLE, cover=True)})
    result = acquirer.acquire({"canonical_paper_id": "target", "title": TITLE, "doi": "10.1234/target", "html_url": "https://example.test/landing"})
    assert result.status == "published", result.to_dict()
    assert result.material_depth == "fulltext"
    assert result.artifacts[0].metadata["identity"]["basis"] == "title_author_year"
    assert calls[-2:] == ["https://example.test/wrong.pdf", "https://example.test/viewcontent.cgi?article=9"]
    assert any(row.get("reason") == "pdf_identity_mismatch" for row in result.attempts)


def test_wrong_pdf_falls_back_to_real_abstract(tmp_path, monkeypatch):
    landing = b'<html><meta name="citation_pdf_url" content="/wrong.pdf"></html>'
    acquirer, _ = _acquirer(tmp_path, monkeypatch, {"https://example.test/landing": landing, "https://example.test/wrong.pdf": _pdf(OTHER_TITLE)})
    result = acquirer.acquire({"canonical_paper_id": "target", "title": TITLE, "doi": "10.1234/target", "abstract": "A real supplied abstract about the requested work.", "html_url": "https://example.test/landing"})
    assert result.status == "published", result.to_dict()
    assert result.material_depth == "abstract"
    assert not any(artifact.kind == "pdf" for artifact in result.artifacts)


@pytest.mark.parametrize("expected_title,uniform", [(TITLE, True), ("", False)])
def test_no_independent_header_retains_body_as_unverified_partial(tmp_path, monkeypatch, expected_title, uniform):
    acquirer, _ = _acquirer(tmp_path, monkeypatch, {"https://example.test/article.pdf": _pdf("Ordinary body text only", uniform=uniform)})
    result = acquirer.acquire({"canonical_paper_id": "target", "title": expected_title, "doi": "10.1234/target", "is_oa": True, "pdf_url": "https://example.test/article.pdf"})
    assert result.status == "published", result.to_dict()
    assert result.material_depth == "structured_partial"
    assert result.artifacts[0].metadata["identity_verified"] is False
    assert any(gap["kind"] == "identity" for gap in result.known_gaps)


def test_multiblock_title_ignores_vertical_margin_and_generated_metadata(tmp_path, monkeypatch):
    title = "Complete amplitude and phase control of light using broadband holographic metasurfaces"
    with fitz.open() as document:
        document.set_metadata({"title": "Microsoft Word - manuscript-final.docx"})
        page = document.new_page()
        page.insert_text((50, 60), "Complete amplitude and phase control of light using", fontsize=18)
        page.insert_text((80, 86), "broadband holographic metasurfaces", fontsize=18)
        page.insert_text((25, 600), "Repository preprint annotation with a date", fontsize=24, rotate=90)
        page.insert_textbox((40, 130, 560, 700), "The actual research body and methods are readable. " * 25, fontsize=10)
        data = document.tobytes()
    headers = material._pdf_header_identities(data)
    assert headers == [{"title": title, "identity_basis": "pdf_initial_page_title"}]
    acquirer, _ = _acquirer(tmp_path, monkeypatch, {"https://example.test/article.pdf": data})
    result = acquirer.acquire({"canonical_paper_id": "target", "title": title, "doi": "10.1234/target", "is_oa": True, "pdf_url": "https://example.test/article.pdf"})
    assert result.material_depth == "fulltext"


def test_uncorroborated_heading_conflict_preserves_unverified_body(tmp_path, monkeypatch):
    with fitz.open(stream=_pdf("A Large Section Heading"), filetype="pdf") as document:
        document.set_metadata({"title": "Microsoft Word - unrelated-filename.docx"})
        data = document.tobytes()
    acquirer, _ = _acquirer(tmp_path, monkeypatch, {"https://example.test/article.pdf": data})
    result = acquirer.acquire({"canonical_paper_id": "target", "title": TITLE, "doi": "10.1234/target", "is_oa": True, "pdf_url": "https://example.test/article.pdf"})
    assert result.material_depth == "structured_partial"
    assert result.artifacts[0].metadata["identity_verified"] is False

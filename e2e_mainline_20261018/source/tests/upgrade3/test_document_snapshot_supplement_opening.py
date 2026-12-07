"""A diagnosis-only classifier candidate; production sources are untouched."""
import importlib.util
import sys
from pathlib import Path

import pytest

from optomind_research.runtime.upgrade3 import document_snapshot as CANDIDATE


def _block(text, kind="paragraph", *, page=1, research=True):
    return {"block_id": text[:20], "text_normalized": text, "block_type": kind,
            "source_document_id": "body", "research_content": research,
            "locator": {"xml_path": "/article/body[1]/p[1]", "page": page}}


@pytest.mark.parametrize("blocks,expected", [
    ([_block("Figure image region; pixels have not been interpreted.", "figure_caption"),
      _block("In the format provided by the authors and unedited."),
      _block("The actual article title", "heading", research=False),
      _block("A. Author and B. Author"), _block("Department of Physics, University"),
      _block("SUPPLEMENTARY INFORMATION", "heading", research=False)], True),
    ([_block("Articles SUPPLEMENTARY INFORMATION", "heading", research=False)], True),
    ([_block("The article title: supplementary materials", "heading", research=False)], True),
    ([_block("Supporting Information for:", "heading", research=False)], True),
    ([_block("Introduction", "heading", research=False),
      _block("See Supporting Information for fabrication details.")], False),
    ([_block("Introduction", "heading", research=False), _block("The main article findings."),
      _block("Supporting Information", "heading", page=2, research=False)], False),
    ([_block("Main article methods and results. " * 100 + "Supporting Information", page=None)], False),
])
def test_bounded_opening_declaration(blocks, expected):
    manifest = {"source_documents": [{"source_document_id": "body", "role": "docling_basic"}]}
    assert CANDIDATE.classify_source_material_roles(manifest, blocks)["supplementary_only"] is expected

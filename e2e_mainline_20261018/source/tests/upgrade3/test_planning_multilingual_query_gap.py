"""Bounded local-search checks for non-ASCII FTS and query checkpoint reuse."""

import sqlite3

from optomind_research.runtime.upgrade3 import planning_material_search as search
from optomind_research.runtime.upgrade3 import planning_material_triage as triage
from optomind_research.runtime.upgrade3 import planning_retrieval_loop as loop


def _index(tmp_path, text):
    path = tmp_path / "material.sqlite"
    with search.PlanningMaterialIndex(path) as index:
        index.upsert_paper(search.PaperRecord("P1", "P1", "Generic study", "2026", ""))
        index.add_segments("P1", [{"segment_kind": "document_block", "ordinal": 0,
                                   "section_path": ["Results"], "text": text}])
        index.record_term_document_frequency()
        index.commit()
    return path


def test_non_ascii_question_matches_real_fts_anchor(tmp_path):
    body = "绿色屋顶材料在高温循环条件下改变涂层裂纹起始，实测边界明确。"
    path = _index(tmp_path, body)
    with search.PlanningMaterialIndex(path, readonly=True) as index:
        result = search.search(index, "绿色屋顶材料裂纹", top_papers=1)
        term = search.concept_term("涂层")
        matched = index._conn.execute(
            "SELECT COUNT(*) FROM segment_fts WHERE segment_fts MATCH ?",
            (search.fts_query([term]),),
        ).fetchone()[0]
        raw = index._conn.execute("SELECT text FROM segment_fts").fetchone()[0]

    assert result.found
    assert result.hits[0].text == body
    assert matched == 1
    assert body in raw
    assert any(form.startswith("u") for form in result.query_terms[0].forms)
    assert search._non_ascii_query_terms("ßİ")


def test_legacy_v2_write_upgrade_rebuilds_fts_and_preserves_material(tmp_path):
    body = "绿色屋顶材料在高温循环条件下改变涂层裂纹起始；thermal conductivity remained bounded."
    path = _index(tmp_path, body)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE index_meta SET value=? WHERE key='schema_version'",
            (search.LEGACY_INDEX_SCHEMA_VERSION,),
        )
        conn.execute("DELETE FROM segment_fts")
        conn.execute(
            "INSERT INTO segment_fts(text, segment_id, paper_id, segment_kind) "
            "SELECT text, segment_id, paper_id, segment_kind FROM segments"
        )
        conn.execute("DELETE FROM term_df")
        conn.commit()

    before = path.read_bytes()
    with search.PlanningMaterialIndex(path, readonly=True) as index:
        assert index._conn.execute(
            "SELECT value FROM index_meta WHERE key='schema_version'"
        ).fetchone()[0] == search.LEGACY_INDEX_SCHEMA_VERSION
        english = search.search(index, "thermal conductivity", top_papers=1)
        legacy_cjk = index._conn.execute(
            "SELECT COUNT(*) FROM segment_fts WHERE segment_fts MATCH ?",
            (search.fts_query([search.concept_term("涂层")]),),
        ).fetchone()[0]
        assert english.found and english.hits[0].paper_id == "P1"
        assert legacy_cjk == 0
    assert path.read_bytes() == before

    with search.PlanningMaterialIndex(path) as index:
        assert index._conn.execute(
            "SELECT value FROM index_meta WHERE key='schema_version'"
        ).fetchone()[0] == search.INDEX_SCHEMA_VERSION
        migrated_cjk = index._conn.execute(
            "SELECT COUNT(*) FROM segment_fts WHERE segment_fts MATCH ?",
            (search.fts_query([search.concept_term("涂层")]),),
        ).fetchone()[0]
        english = search.search(index, "thermal conductivity", top_papers=1)
        assert migrated_cjk == 1
        assert english.found and english.hits[0].paper_id == "P1"
        assert index.paper("P1")["title"] == "Generic study"
        assert index.segments_for("P1", "document_block")[0]["text"] == body
        assert index.document_frequency(search.concept_term("涂层").forms[0]) == 1


def test_query_ready_and_restored_state_queries_reach_local_pass(tmp_path):
    query = {"query_type": "keyword", "query_text": "thermal conductivity material conditions",
             "facet_id": "F1"}
    index_path = _index(
        tmp_path,
        "Thermal conductivity material conditions changed after controlled heating.",
    )
    with search.PlanningMaterialIndex(index_path) as index:
        index.upsert_paper(search.PaperRecord("SCOPE", "SCOPE", "Context only", "2026", ""))
        index.add_segments(
            "SCOPE",
            [{"segment_kind": "document_block", "ordinal": 0,
              "section_path": ["Context"], "text": "scope is context only and contains no measured material relation."}],
        )
        index.record_term_document_frequency()
        index.commit()
    need = loop.InformationNeed(
        "N-replay", "中文问题：材料条件如何影响导热？", owners=("C1",),
        user_scope="scope is context only",
    )
    signature = loop._need_signature(need)
    journal_path = tmp_path / "retrieval.jsonl"
    journal = loop.RetrievalJournal(journal_path)
    journal.record({
        "need_id": need.need_id,
        "need_signature": signature,
        "round": 1,
        "status": "query_ready",
        "counts_as_round": False,
        "queries": [query],
        "query_source": "paid_replay",
        "query_spec": {"round": 1, "targeted_queries": [query]},
    })
    captured = []

    def local_triage(*, gap, round_index):
        with search.PlanningMaterialIndex(index_path, readonly=True) as index:
            judgment = triage.triage_gap(index, gap, judge=None, top_papers=1)
        captured.append({"gap": gap.to_dict(), "judgment": judgment.to_dict()})
        return captured[-1]["judgment"]

    config = loop.LoopConfig(index_path=index_path, journal_path=journal_path, max_rounds=1)
    loop.run_retrieval_loop([need], config, local_triage=local_triage, external_closure=None)

    # Reopen a terminal saved attempt so the next local pass consumes the
    # restored state.queries path as well as the prepared checkpoint.
    journal.record({
        "need_id": need.need_id,
        "need_signature": signature,
        "round": 1,
        "status": "stopped_budget",
        "action": "stop",
        "counts_as_round": True,
        "queries": [query],
        "query_status": "ready",
    })
    loop.run_retrieval_loop(
        [need], config, local_triage=local_triage, external_closure=None,
        retry_need_ids=[need.need_id],
    )

    assert len(captured) == 2
    assert all(row["gap"]["concepts"] == [query["query_text"]] for row in captured)
    assert all(row["gap"]["user_scope"] == "scope is context only" for row in captured)
    assert all(
        {passage["paper_id"] for passage in row["judgment"]["passages"]} == {"P1"}
        for row in captured
    )


"""离线问答回归。只用临时 FTS 和索引样本，禁止初始化向量库或连接大模型。"""
import sys
import threading
from types import SimpleNamespace

import pytest

from src import acl, diagram_index, engine, fulltext, glossary


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("SECURITY_ENABLED", "false")
    monkeypatch.setenv("RERANK_ENABLED", "false")
    monkeypatch.setenv("RETRIEVAL_TOP_K", "8")
    monkeypatch.setenv("RERANK_POOL", "12")
    monkeypatch.setenv("RERANK_TOP_N", "6")
    monkeypatch.setattr(engine, "_init_engine", lambda: {})
    monkeypatch.setattr(engine, "_retrieve_semantic", lambda *args: [])
    monkeypatch.setattr(glossary, "table", lambda: {})


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "fts.db")
    monkeypatch.setattr(fulltext, "_tls", threading.local())
    monkeypatch.setattr(fulltext, "_conn", None)
    monkeypatch.setattr(fulltext, "_init_path", path)
    monkeypatch.setattr(diagram_index, "_DB", path)
    conn = fulltext.init_fts(path)
    try:
        yield conn
    finally:
        conn.close()


def _row(name, text, kind="manual", model="S207D"):
    return dict(doc_id=name, doc_name=name, doc_type=kind, machine_model=model,
                section_title="章节", text=text)


def _page(db, name, page, token, model="S207D", text=None):
    diagram_index._ensure_tables(db)
    fulltext.ingest_fts(f"{name}_{page}", name, "circuit_diagram", model,
                        f"第{page}页", text or f"{token} 接线 {page}", f"/图纸/{name}")
    db.execute("INSERT INTO diagram_tokens VALUES (?, ?, 'circuit_diagram', ?)",
               (token, name, page))
    db.commit()


@pytest.mark.parametrize(("token", "question"), [
    ("IU-DRV1-X4P", "iu-drv1-x4p接哪块板？"),
    ("7214A2W-E", "7214A2W-E连到哪？"),
    ("4S095-884", "4S095-884 的对端"),
])
def test_diagram_index_lookup_and_page_citation(db, token, question, monkeypatch):
    for page in range(1, 5):
        _page(db, "配线.pdf", page, token)
    before = db.execute("PRAGMA schema_version").fetchone()
    calls = []
    lookup = diagram_index.lookup_identifiers

    def spy(query, **kwargs):
        calls.append(query)
        return lookup(query, **kwargs)

    monkeypatch.setattr(diagram_index, "lookup_identifiers", spy)
    results, kind = engine._retrieve_with_router(question)
    assert db.execute("PRAGMA schema_version").fetchone() == before
    assert calls == [token] and kind == "exact"
    assert [r["page_start"] for r in results] == [1, 2, 3, 4]  # 不再受两页上限影响
    assert results[0]["score"] == pytest.approx(.7 / 60)
    context, refs, data, ok = engine._build_context(results)
    assert ok and token in context and "第 1 页" in refs[0]
    assert data[0]["page"] == 1 and data[0]["file_path"] == "/图纸/配线.pdf"


def test_board_lookup_uses_acl_model_and_current_text_before_pinning(db, monkeypatch):
    monkeypatch.setenv("SECURITY_ENABLED", "true")
    user = acl.User("test", "engineer", 3, frozenset({"cat:circuit"}))
    token = "IU-DRV1-X4P"
    _page(db, "受限.pdf", 1, token)
    _page(db, "异型.pdf", 2, token, model="S308F")
    _page(db, "旧索引.pdf", 3, token, text="相似板 IU-DRV1-X4PA")
    _page(db, "正确.pdf", 4, token)
    db.execute("CREATE TABLE doc_acl (doc_id, review_status, sec_level, category, customer)")
    db.execute("""INSERT INTO doc_acl SELECT doc_id, 'approved', 2, 'circuit', 'none'
                  FROM doc_meta WHERE doc_name != '受限.pdf'""")
    db.commit()
    q = f"S207D {token} 接哪块板"
    rows, _ = engine._retrieve_with_router(q, user=user)
    assert [r["doc_name"] for r in rows] == ["正确.pdf"]
    with pytest.raises(acl.PermissionDenied):
        engine._retrieve_with_router(q)


def test_missing_diagram_index_does_not_create_tables(db):
    before = db.execute("PRAGMA schema_version").fetchone()
    engine._retrieve_with_router("IU-DRV1-X4P 接哪块板")
    assert db.execute("PRAGMA schema_version").fetchone() == before


def test_shared_cn_and_semantic_neighbor_do_not_override_board(db, monkeypatch):
    _page(db, "错板.pdf", 1, "CN12", text="IU-PWR2-X4P CN12")
    _page(db, "配线.pdf", 2, "IU-DRV1-X4P")
    other = _row("相似板.pdf", "IU-DRV1-X4PA", "circuit_diagram")
    monkeypatch.setattr(engine, "_retrieve_semantic", lambda *a, **kw: [
        SimpleNamespace(metadata=other, score=.9, get_content=lambda: other["text"])])
    results, _ = engine._retrieve_with_router("IU-DRV1-X4P CN12接哪块板")
    assert [r["doc_name"] for r in results] == ["配线.pdf"]


def test_code_fallback_to_original_text_respects_boundaries(db):
    for code in ("#F4205107H", "ALG-F42051078", "ABC-F4205107"):
        fulltext.ingest_fts(code, "e_al", "error_code", "S207D", code, f"{code} 现场写法")
    results, _ = engine._retrieve_with_router("机台8632018报ALG-F4205107怎么排查")
    assert [r["doc_id"] for r in results] == ["#F4205107H"]
    assert results[0]["exact_match"] == "ALG-F4205107"


def test_compound_query_exact_and_entities_run_together_and_keep_identity(monkeypatch):
    q = "S207D机台8632018报ALG-F4205107，AIS 对准异常如何排查？"
    actor = acl.User("tester", "engineer", 3)
    barrier = threading.Barrier(2, timeout=3)
    calls = []
    exact = _row("错误码原文", "ALG-F4205107 定义", "error_code")
    entity = _row("对准手册", "AIS 对准")

    def by_code(code, limit, user, machine_model=None):
        assert user is acl.get_current_user() is actor
        calls.append(code)
        barrier.wait()
        return [_row("异型记录", code, model="S308F"), exact]

    def by_text(term, limit, user, machine_model=None):
        assert user is acl.get_current_user() is actor
        calls.append(term)
        if term == "对准":
            barrier.wait()
            return [entity]
        return []

    monkeypatch.setattr(fulltext, "search_fts_exact", by_code)
    monkeypatch.setattr(fulltext, "search_fts", by_text)
    monkeypatch.setattr(glossary, "expansions", lambda *a, **kw: ["Alignment"])
    monkeypatch.setattr(engine, "_retrieve_semantic", lambda *a, **kw: [
        SimpleNamespace(metadata=entity, score=.9, get_content=lambda: entity["text"])])
    monkeypatch.setattr(engine, "_rerank", lambda q, rows, n: rows[::-1][:n])
    current = acl.set_current_user(actor)
    try:
        results, kind = engine._retrieve_with_router(q, mode="troubleshoot", user=actor)
    finally:
        acl.reset_current_user(current)
    assert kind == "exact"
    assert {"ALG-F4205107", "AIS", "对准", "Alignment"} <= set(calls)
    assert [r["doc_name"] for r in results] == ["错误码原文", "对准手册"]
    assert results[1]["source"] == "fts+semantic"


def test_multi_code_and_board_survive_rerank_together(db, monkeypatch):
    _page(db, "配线.pdf", 1, "IU-DRV1-X4P")
    fulltext.ingest_fts("a", "原文", "error_code", "S207D", "ALG", "ALG-F4205107 定义")
    fulltext.ingest_fts("b", "原文", "error_code", "S207D", "STG", "STG-29-80 定义")
    fulltext.ingest_fts("c", "手册", "manual", "S207D", "部件", "AIS 对准")
    monkeypatch.setenv("RERANK_TOP_N", "3")
    monkeypatch.setattr(engine, "_rerank", lambda q, rows, n: rows[::-1][:n])
    results, _ = engine._retrieve_with_router("AIS报ALG-F4205107和STG-29-80，IU-DRV1-X4P连到哪")
    assert [r["exact_match"] for r in results] == ["ALG-F4205107", "STG-29-80", "diagram"]


def test_configured_sop_versions_share_one_slot_before_cutoff(monkeypatch):
    rows = [
        _row("07-RR（OCR）.pdf", "扫描文本步骤 1"),
        _row("SOP — Reticle Rotation (RR) Measurement.docx", "文字版步骤一", "sop"),
        _row("判定标准.pdf", "另一份参考"),
    ]
    monkeypatch.setattr(fulltext, "search_fts", lambda *a, **kw: rows)
    monkeypatch.setenv("RERANK_TOP_N", "2")
    monkeypatch.setenv("RERANK_POOL", "2")
    results, _ = engine._retrieve_with_router("测量")
    assert [r["doc_name"] for r in results] == ["07-RR（OCR）.pdf", "判定标准.pdf"]
    context, refs, data, ok = engine._build_context(rows)
    assert ok and "文字版" not in context and "[参考资料 2]" in context
    assert len(refs) == len(data) == 2
    assert [d["index"] for d in data] == [1, 2]
    assert data[1]["doc_name"] == "判定标准.pdf"


def test_normalized_sha1_and_sop_fallback_keep_numbers_and_sections(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "_DOC_ALIASES", tmp_path / "missing.json")
    rows = [
        _row("修订1_OCR.pdf", "ＡＩＳ：设为 -1.0 V。"),
        _row("修订1.docx", "文字版重排", "sop"),
        _row("修订2.docx", "新方法", "sop"),
        _row("其他来源", "**ais** 设为\n-1.0v"),
        _row("手册", "AIS 设为 1.0 V"),
        dict(_row("手册", "AIS 设为 10 V"), section_title="第二章"),
    ]
    assert engine._dedupe_references(rows) == [rows[i] for i in (0, 2, 4, 5)]


@pytest.mark.parametrize("term", ["ALG-F4205107", "IU-DRV1-X4P", "encoder", "对准"])
def test_llm_rerank_prompt_centers_on_hit_without_mutating_source(monkeypatch, term):
    text = "S207D " + "甲" * 500 + term.lower() + "乙" * 500
    rows = [_row("A", text), _row("B", "无关键词")]
    prompts = []
    llm = SimpleNamespace(complete=lambda p: prompts.append(p) or "0")
    monkeypatch.setitem(sys.modules, "llama_index.core", SimpleNamespace(Settings=SimpleNamespace(llm=llm)))
    monkeypatch.setenv("RERANK_ENABLED", "true")
    monkeypatch.setenv("RERANK_PROVIDER", "llm")
    result = engine._rerank(f"S207D {term} 异常", rows, 1)
    assert result[0]["text"] == text
    window = prompts[0].split("章节：", 1)[1].splitlines()[0]
    assert len(window) == 180
    assert abs(window.index(term.lower()) + len(term) / 2 - 90) <= 1


def test_window_at_edges_short_and_no_hit():
    center = engine._hit_window
    assert center("短", ["短"]) == "短"
    assert center("头" + "x" * 500, ["头"]) == "头" + "x" * 179
    assert center("x" * 500 + "尾", ["尾"]) == "x" * 179 + "尾"
    assert center("abcde", ["miss"], 3) == "abc"


def test_api_rerank_uses_centered_window_offline(monkeypatch):
    documents = []

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, url, headers, json):
            documents.extend(json["documents"])
            return SimpleNamespace(raise_for_status=lambda: None,
                                   json=lambda: {"results": [{"index": 0, "relevance_score": .9}]})

    monkeypatch.setitem(sys.modules, "httpx", SimpleNamespace(Client=lambda **kw: Client()))
    text = "甲" * 2000 + "#F4205107H" + "乙" * 2000
    engine._rerank_api("ALG-F4205107", [_row("原文", text)], 1)
    sample = documents[0].splitlines()[1]
    assert len(sample) == 1500 and sample.index("F4205107") == 746


def test_streaming_agent_gets_exact_evidence_and_deduplicates_sop(db, monkeypatch):
    monkeypatch.setenv("AGENT_ALWAYS", "true")
    monkeypatch.setitem(sys.modules, "llama_index.core", SimpleNamespace(Settings=None))
    for name, model in [("错误机型", "S308F"), ("报警原文", "S207D")]:
        fulltext.ingest_fts(name, name, "error_code", model, "ALG", "ALG-F4205107 定义")
    history = [{"role": "user", "content": "S207D"}]
    q = "报ALG-F4205107，如何排查？同时查测量步骤"

    def run(question, messages):
        assert question == q
        assert "报警原文" in messages[-1]["content"] and "错误机型" not in messages[-1]["content"]
        names = ["07-RR.pdf", "SOP — Reticle Rotation (RR) Measurement.docx", "其他"]
        refs = [dict(index=i, doc_name=n, cite_text=n) for i, n in enumerate(names, 1)]
        yield dict(kind="answer", text="排查结果", citations_data=refs, has_result=True)

    fake = SimpleNamespace(run_agent_sync=run, history_text=str,
                           ReActStreamParser=lambda: SimpleNamespace(flush=list, answer_started=False))
    monkeypatch.setitem(sys.modules, "src.agent", fake)
    *_, final = engine.query_stream(q, mode="troubleshoot", history=history)
    assert len(history) == 1
    _, done, citations, data, ok = final
    assert done and ok and [d["doc_name"] for d in data] == ["报警原文", "07-RR.pdf", "其他"]
    assert [d["index"] for d in data] == [1, 2, 3]
    assert citations[-1] == "[3] 其他"

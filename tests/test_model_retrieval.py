"""用本地 SQLite FTS5 复现前 8 条均为其他机型的场景，覆盖真实工具入口。"""
import threading
from types import SimpleNamespace

import pytest

from src import acl, engine, fulltext, glossary, router


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "fts.db")
    monkeypatch.setenv("SECURITY_ENABLED", "false")
    monkeypatch.setenv("FTS_DB_PATH", path)
    monkeypatch.setenv("ERROR_TEXT_DIR", str(tmp_path))
    monkeypatch.setenv("RERANK_ENABLED", "false")
    monkeypatch.setenv("RETRIEVAL_TOP_K", "8")
    monkeypatch.setattr(fulltext, "_tls", threading.local())
    monkeypatch.setattr(fulltext, "_conn", None)
    monkeypatch.setattr(fulltext, "_init_path", None)
    con = fulltext.init_fts(path)
    yield con
    con.close()


def insert(i, tag, dtype="manual", text="encoder 对焦 E-5301", section="第 27 页"):
    fulltext.ingest_fts(str(i), f"manual-{i}.pdf", dtype, tag, section, text)


def populate():
    for i in range(32):
        insert(i, "S307E" if i % 2 else "COMMON,S307E", text="encoder 对焦 E-5301 " * 6)
    for i in range(32, 42):
        insert(i, "S207D,S206D")


@pytest.mark.parametrize("query, explicit", [
    ("NSR-S207D encoder", None), ("encoder", "nsr-s207d"), ("NSR-S206D 对焦", None),
    ("对焦", "S207D"), ("SEB12 encoder", None), ("S307E encoder", "S207D"),
])
def test_fts_and_short_like_filter_before_limit(db, query, explicit):
    populate()
    rows = fulltext.search_fts(query, machine_model=explicit, doc_type="manual", limit=8)
    assert len(rows) == 8
    assert all(r["machine_model"] == "S207D,S206D" for r in rows)


def test_match_does_not_silently_fall_back_to_like(db, monkeypatch):
    insert(1, "S206D,NSR-S207D")
    insert(2, "S207D2")
    insert(3, "XS207D")
    insert(4, "S207D", dtype="fault_history")
    insert(5, "", text="encoder")
    db.execute("UPDATE doc_meta SET machine_model='S307E' WHERE doc_id='5'")
    monkeypatch.setattr(fulltext, "_search_like", lambda *a: pytest.fail("MATCH 意外降级"))
    rows = fulltext.search_fts("encoder", machine_model="NSR-S207D", doc_type="manual")
    assert [r["doc_id"] for r in rows] == ["1"]
    assert len(fulltext.search_fts("encoder")) == 5


def test_exact_and_common_with_acl(db, monkeypatch):
    monkeypatch.setenv("SECURITY_ENABLED", "true")
    db.execute("CREATE TABLE doc_acl(doc_id TEXT, review_status, sec_level, category, customer, models)")
    for i, (tag, allowed) in enumerate([("S207D", False), ("S307E", True), ("COMMON", True),
                                        ("S206D, S207D", True), ("S207D2", True)]):
        insert(i, tag)
        db.execute("INSERT INTO doc_acl VALUES (?,?,3,'oem_manual','none',?)",
                   (str(i), "approved" if allowed else "pending", f",{tag},"))
    user = acl.User("u", "engineer", 3, frozenset({"cat:oem_manual"}))
    with pytest.raises(acl.PermissionDenied):
        fulltext.search_fts_exact("NSR-S207D E-5301")
    for rows in (fulltext.search_fts_exact("NSR-S207D E-5301", user=user),
                 fulltext.search_fts("S207D 对焦", user=user)):
        assert {r["doc_id"] for r in rows} == {"2", "3"}


def test_mcp_displays_model_platform_page_and_preserves_exact_match(db):
    from mcp_server import nikon_search, nikon_search_error_code
    populate()
    result = nikon_search_error_code("NSR-S207D E-5301")
    assert "8 matches" in result and "[S207D/X4]" in result and "[第 27 页]" in result
    assert "S307E" not in result
    assert "S207D,S206D" in nikon_search("encoder", machine_model="NSR-S207D")
    insert(50, "COMMON,S207D", text="STG-10-17\n■ STG - 19 ■", section="报警")
    insert(51, "S307E", text="STG-10-17", section="错误资料")
    result = nikon_search_error_code("SEB10 STG - FATAL - E Detail: 60730410 FFF0FE17")
    assert "[S207D/X4] [STG 章第 19 页]" in result
    assert "COMMON" not in result and "错误资料" not in result


@pytest.mark.parametrize("question", ["NSR-S207D E-5301", "S207D encoder", "SEB10 RR"])
def test_router_passes_original_model_to_every_recall(db, monkeypatch, question):
    populate()
    monkeypatch.setattr(glossary, "expansions", lambda *a, **k: ["encoder"])
    monkeypatch.setattr(glossary, "augment", lambda q: q)
    monkeypatch.setattr(engine, "_init_engine", lambda: {})
    calls = []

    def fake_nodes(eng, query, user, top_k, want_models):
        calls.append((query, top_k, want_models))
        return []

    monkeypatch.setattr(engine, "_retrieve_semantic", fake_nodes)
    rows, _ = engine._retrieve_with_router(question)
    assert calls == [(question.split()[-1], 8, ["S207D"])]
    assert rows and all(r["machine_model"] == "S207D,S206D" for r in rows)


def test_merge_filters_before_pool_and_keeps_semantic_page():
    rows = [{"doc_id": str(i), "machine_model": "S307E"} for i in range(40)]
    matching = {"doc_id": "hit", "machine_model": "COMMON,S207D", "section_title": "alarm"}
    node = SimpleNamespace(metadata={**matching, "page_start": 7})
    merged = router.merge_results(rows + [matching], [node], query="NSR-S207D", top_n=1)
    assert len(merged) == 1 and merged[0]["source"] == "fts+semantic"
    context, _, citations, _ = engine._build_context(merged)
    assert "适用机型：S207D" in context and citations[0]["page"] == 7


def test_agent_uses_history_for_codes_keywords_and_semantic(db, monkeypatch):
    from src import tools
    populate()
    insert(43, "S207D", dtype="fault_history")
    monkeypatch.setattr(tools, "_vision_available", lambda: False)
    monkeypatch.setattr(glossary, "expansions", lambda *a, **k: [])
    monkeypatch.setattr(engine, "_init_engine", lambda: {"top_k": 8})
    calls = []

    def fake_nodes(eng, query, user, top_k, want_models):
        calls.append((top_k, want_models))
        return []

    monkeypatch.setattr(engine, "_retrieve_semantic", fake_nodes)
    history = [{"role": "user", "content": [{"type": "text", "text": "NSR-S207D"}]}]
    collector = tools.SourceCollector()
    functions = {t.metadata.name: t.fn for t in tools.build_tools(
        collector, retriever=object(), question="如何处理", history=history)}
    result = functions["error_code_lookup"]("E-5301")
    assert "[S207D/X4]" in result and "[第 27 页]" in result and "S307E" not in result
    assert "[S207D,S206D]" in functions["keyword_search"]("encoder")
    assert "manual-43.pdf" in functions["fault_history_lookup"]("encoder")
    functions["semantic_search"]("encoder")
    assert calls == [(8, ["S207D"])]


def test_team_fts_keeps_prefix_and_filters_before_limit(tmp_path):
    from contextlib import closing
    from api.server import _search_fts_with_conn
    from src.fts_factory import create_fts_connection
    with closing(create_fts_connection(str(tmp_path / "teams.db"), team_id="demo")) as c:
        for i, tag in enumerate(["S307E"] * 20 + ["S207D,S206D"] * 9):
            c.execute("INSERT INTO demo_doc_fts VALUES (?, 'manual', 'manual', ?, '', 'encoder E-5301')",
                      (str(i), tag))
        for word, exact in [("encoder", False), ("E-5301", True)]:
            hits = _search_fts_with_conn(c, "demo_", word, exact=exact, want=["S207D"])
            assert len(hits) == 8 and all(r["machine_model"] == "S207D,S206D" for r in hits)


def test_sop_auto_model_filters_before_grouping(tmp_path, monkeypatch):
    from contextlib import closing
    from src import sop_index
    monkeypatch.setenv("SECURITY_ENABLED", "false")
    monkeypatch.setattr(sop_index, "DB", str(tmp_path / "sop.db"))
    monkeypatch.setattr(sop_index, "_matrix", lambda: ([], []))
    monkeypatch.setattr(glossary, "expansions", lambda q: [])
    with closing(sop_index._conn()) as c:
        for i, tag in enumerate(["S307E", "COMMON,S207D"]):
            c.execute("""INSERT INTO procedures(doc_id,doc_name,doc_type,machine_model,
                         title,breadcrumb,steps,n_steps,group_key) VALUES (?,?, 'manual',?,
                         'encoder','', '[]',2,'same')""", (str(i), f"manual-{i}", tag))
        c.commit()
    assert sop_index.search("SEB11 encoder", k=1)[0]["machine_model"] == "S207D"
    assert sop_index.search("encoder", want_models=["S307E"])[0]["machine_model"] == "S307E"
    assert sop_index.search("encoder", machine_model="NSR-S208") == []


def test_markdown_dispatch_retains_common_and_model(db, tmp_path, monkeypatch):
    from scripts import sync_kwiki
    from src import acl_classify
    monkeypatch.setattr(sync_kwiki, "MIRROR", tmp_path)
    monkeypatch.setattr(sync_kwiki, "_ensure_embed", lambda: None)
    monkeypatch.setattr(acl_classify, "apply_doc_acl", lambda *a: None)
    doc = tmp_path / "光刻原理" / "我的经验库" / "S207D_经验.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("encoder E-5301")
    sync_kwiki.ingest_dispatch(doc, "manual")
    assert fulltext.search_fts("S207D encoder")[0]["machine_model"] == "COMMON,S207D"
    assert not fulltext.search_fts("S307E encoder")

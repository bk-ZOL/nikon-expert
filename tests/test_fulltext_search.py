"""NE-008：真实 SQLite FTS5 查询，仅用临时库，不加载向量或模型。"""
import pytest

from src import acl, fulltext


def add(key, text, *, title="", kind="manual", model="S207D"):
    fulltext.ingest_fts(key, "Book", kind, model, title, text, "/Book")


def ids(rows):
    return [row["doc_id"] for row in rows]


@pytest.mark.parametrize("term", ["pre-aligner", "NSR-S207D", 'A"B:123', "sensor(2)*"])
def test_punctuation_uses_fts_phrase_without_like_rescue(fts_db, term):
    add("one", term)
    add("two", term.replace("-", " ").replace('"', "").replace("*", ""))
    rows, relaxed = fulltext.search_fts_ex(term, allow_or=True)
    assert not relaxed and ids(rows) == ["one"]
    # LIKE 路径按次数给负整数分，FTS 应直接返回 BM25。
    assert -1 < rows[0]["score"] < 0
    assert rows[0]["file_path"] == "/Book"


def test_strict_and_wins_across_fields_before_or(fts_db):
    add("partial", "pre-aligner")
    add("both", "NSR-S207D", title="pre-aligner")
    rows, relaxed = fulltext.search_fts_ex(
        "pre-aligner NSR-S207D", doc_type="manual", machine_model="S207D", allow_or=True,
    )
    assert not relaxed and ids(rows) == ["both"]


def test_engine_stays_strict_and_exact_keeps_spaces(fts_db):
    add("gap", "stage motor calibration")
    add("partial", "stage")
    assert ids(fulltext.search_fts("stage calibration")) == ["gap"]
    assert fulltext.search_fts_exact("stage calibration") == []
    assert fulltext.search_fts('"stage calibration"') == []
    assert fulltext.search_fts("stage absent") == []
    assert fulltext.search_fts_ex("stage absent") == ([], False)
    assert set(ids(fulltext.search_fts("stage absent", allow_or=True))) == {"partial", "gap"}


def test_or_ranks_distinct_terms_then_bm25_before_limit(fts_db):
    add("freq", "encoder " * 15)
    add("long", "encoder motor " + "padding " * 200)
    add("short", "encoder motor")
    add("single", "sensor")
    rows, relaxed = fulltext.search_fts_ex(
        "encoder ENCODER motor sensor SENSOR sensor", limit=2, allow_or=True,
    )
    assert relaxed and ids(rows) == ["short", "long"]
    expected = dict(fts_db.execute(
        "SELECT doc_id, bm25(doc_fts) FROM doc_fts WHERE doc_fts MATCH ?",
        ('"encoder" OR "motor" OR "sensor"',),
    ))
    assert expected["single"] < expected["long"]
    assert [r["score"] for r in rows] == pytest.approx([expected["short"], expected["long"]])


def test_short_terms_participate_in_both_modes(fts_db):
    add("two", "WL 载台")
    add("one", "encoder")
    assert ids(fulltext.search_fts("wl 载台")) == ["two"]
    assert ids(fulltext.search_fts("S207D 载台")) == ["two"]
    rows, relaxed = fulltext.search_fts_ex("wl 载台 encoder", allow_or=True)
    assert relaxed and ids(rows) == ["two", "one"]


def test_like_treats_pattern_characters_literally(fts_db):
    add("other", "A1B")
    add("literal", "A_B")
    assert ids(fulltext.search_fts("_")) == ["literal"]
    assert fulltext.search_fts("A%B") == []


def test_or_requires_multiple_distinct_terms(fts_db):
    add("one", "encoder")
    for query in ("", "  ", "missing", "missing MISSING"):
        assert fulltext.search_fts_ex(query, allow_or=True) == ([], False)
    assert fulltext.search_fts_ex("missing absent", allow_or=True) == ([], True)


def test_filters_and_acl_apply_before_fallback_and_limit(fts_db, monkeypatch):
    add("hidden", "encoder motor")
    add("wrong-type", "encoder motor", kind="sop")
    add("wrong-model", "encoder motor", model="S206D")
    add("ok", "encoder")
    fts_db.execute("CREATE TABLE doc_acl(doc_id, review_status, sec_level, category, customer)")
    fts_db.executemany(
        "INSERT INTO doc_acl VALUES (?, 'approved', 3, 'oem_manual', 'none')",
        [("wrong-type",), ("wrong-model",), ("ok",)],
    )
    monkeypatch.setenv("SECURITY_ENABLED", "true")
    user = acl.User(uid="u", role="engineer", clearance=3, active_scopes=frozenset({"cat:oem_manual"}))
    rows, relaxed = fulltext.search_fts_ex(
        "encoder motor", doc_type="manual", machine_model="S207D", limit=1, user=user, allow_or=True,
    )
    assert relaxed and ids(rows) == ["ok"]
    with pytest.raises(acl.PermissionDenied):
        fulltext.search_fts_ex("encoder motor", allow_or=True)

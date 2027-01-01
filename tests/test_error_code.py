"""NE-011：用与 ingest_error_text 一致的合成标题验证现场码换算。"""
import pytest

from src import acl, error_code, fulltext


def original(unit, code, body, *, lang="e", model="S207D"):
    name = f"{lang}_{unit.lower()}_0307"
    key = f"{name}_{code}"
    fulltext.ingest_fts(key, name, "error_code", model, f"{unit} #{code}H Test",
                        f"{unit} 错误码 #{code}H\n现场写法：{code}\n{body}")
    return key


@pytest.mark.parametrize("field, expected", [
    ("wlsp-f4-21", ("WL", "F421")),
    ("RLSP-F3-47", ("RL", "F347")),
    ("MAC-00-11", ("MAC", "0011")),
    ("BSA-AB-CD", ("BSA", "ABCD")),
    ("CHMBR-F037", ("CHMBR", "F037")),
    ("AL-51-07", ("AL", "5107")),
    ("ALG-F4205107", ("ALG", "F4205107")),
    ("WL #8000F421H", ("WL", "8000F421")),
    ("F3-47", ("", "F347")),
    ("F037", ("", "F037")),
    ("STG-29-80", None),
    ("XYZ-F4-21", None),
    ("E-5301", None),
    ("WL-G4-21", None),
    ("WL-F4-210", None),
    ("2026-07-24", None),
])
def test_unit_syntax(field, expected):
    assert error_code.parse_unit_code(field) == expected


@pytest.mark.parametrize("field", ["WLSP-F4-21", "WL-F4-21", "F4-21"])
def test_unique_title_retrieves_originals_and_full_code_references(fts_db, field):
    original("WL", "8100F421", "English")
    original("WL", "8100F421", "日本語", lang="j")
    original("RL", "8100AAAA", "正文引用 4000F421 不应成为候选")
    fulltext.ingest_fts("history", "Log", "fault_history", "S207D", "Log", "Ref 8100F421")
    note, query, hits = error_code.search_error_code(field)
    assert "WL #8100F421H" in note and "4000" not in note
    assert query == "8100F421"
    assert {r["doc_name"] for r in hits} == {"e_wl_0307", "j_wl_0307", "Log"}


def test_ambiguous_across_units_never_searches_first_candidate(fts_db, monkeypatch):
    original("WL", "8000F037", "do not show", lang="j")
    original("WL", "8000F037", "do not show")
    original("RL", "8000F037", "do not show")
    original("MAC", "1234F037", "do not show")
    monkeypatch.setattr(fulltext, "search_fts_exact", lambda *a, **k: pytest.fail("重码不得回查"))
    note, query, hits = error_code.search_error_code("F037", limit=1)
    assert not query and not hits
    assert "候选" in note and "4000" not in note
    assert note.count("WL-8000F037") == 1
    assert "RL-8000F037" in note and "MAC-1234F037" in note


def test_multiple_codes_in_one_unit_must_request_full_code(fts_db):
    original("WL", "40000011", "A")
    original("WL", "80000011", "B")
    original("RL", "22220011", "C")
    note = error_code.lookup("WL-00-11")
    assert "候选" in note and "WL-40000011" in note and "WL-80000011" in note
    assert "RL" not in note
    _, query, hits = error_code.search_error_code("WL-80000011")
    assert query == "80000011"
    assert len(hits) == 1 and hits[0]["text"].endswith("B")


def test_units_with_identical_full_code_remain_distinct(fts_db):
    original("AL", "F4205107", "AL only")
    original("ALG", "F4205107", "ALG only")
    for field, unit in [("AL-51-07", "AL"), ("ALG-51-07", "ALG"), ("ALG-F4205107", "ALG")]:
        note, query, hits = error_code.search_error_code(field)
        assert query == "F4205107" and f"{unit} #F4205107H" in note
        assert len(hits) == 1 and hits[0]["text"].endswith(f"{unit} only")


def test_cross_references_never_replace_the_selected_title_or_unit(fts_db):
    target = original("ALG", "F4205107", "long description " * 100)
    original("AL", "AAAAF020", "See ALG #F4205107H")
    fulltext.ingest_fts("wrong", "Book", "manual", "S207D", "Units", "AL-F4205107")
    fulltext.ingest_fts("right", "Book", "manual", "S207D", "Units", "ALG-F4205107")
    _, _, first = error_code.search_error_code("ALG-51-07", limit=1)
    assert [r["doc_id"] for r in first] == [target]
    _, _, hits = error_code.search_error_code("ALG-F4205107")
    assert [r["doc_id"] for r in hits] == [target, "right"]


def test_no_title_match_never_guesses_prefix_silently(fts_db):
    original("AL", "40005107", "AL only")
    fulltext.ingest_fts("wrong", "Log", "fault_history", "S207D", "ALG #40005107H", "log")
    note, query, hits = error_code.search_error_code("ALG-51-07")
    assert query == "ALG-51-07" and "4000" not in note and not hits
    assert not error_code.lookup("UNKNOWN-51-07")


def test_only_visible_candidates_count_for_disambiguation(fts_db, monkeypatch):
    allowed = original("WL", "8100F037", "visible")
    original("RL", "8101F037", "hidden")
    fts_db.execute("CREATE TABLE doc_acl(doc_id, review_status, sec_level, category, customer)")
    fts_db.execute("INSERT INTO doc_acl VALUES (?, 'approved', 3, 'oem_manual', 'none')", (allowed,))
    monkeypatch.setenv("SECURITY_ENABLED", "true")
    user = acl.User(uid="u", role="engineer", clearance=3, active_scopes=frozenset({"cat:oem_manual"}))
    note, query, hits = error_code.search_error_code("F037", user=user)
    assert query == "8100F037" and "8101" not in note
    assert [r["doc_id"] for r in hits] == [allowed]
    with pytest.raises(acl.PermissionDenied):
        error_code.search_error_code("F037")


def test_stg_field_and_screen_still_read_manual_and_detail(fts_db, tmp_path, monkeypatch):
    monkeypatch.setenv("ERROR_TEXT_DIR", str(tmp_path))
    monkeypatch.setenv("ERROR_CODE_LISTS", "S207D S307E Error Code List")
    monkeypatch.setattr(error_code, "_manual_cache", {})
    (tmp_path / "e_st_0540").write_text("#29H\nTest alarm\n  80H: Detail\n    continued\n",
                                        encoding="euc_jp")
    fulltext.ingest_fts("stg", "S207D S307E Error Code List", "manual", "S207D",
                        "Unit Error Code List", "|29|Main|\n||FFFF**80|Recovery|\n■ STG - 12 ■")
    screen = "STG - FATAL - E Detail: 60730429 FFF0FE80 00000000 00000000"
    assert error_code.parse(screen) == [("STG", "29", "80")]
    note = error_code.lookup("STG-29-80")
    assert note == error_code.lookup(screen)
    assert "主码 #29H" in note and "80H：Detail continued" in note
    assert "STG 章第 12 页" in note and "细分码 80：Recovery" in note


def test_stg_unavailable_mirror_keeps_exact_search(fts_db, monkeypatch):
    def unavailable(*args):
        raise OSError("test mirror unavailable")

    monkeypatch.setattr(error_code, "from_text_file", unavailable)
    fulltext.ingest_fts("log", "Log", "fault_history", "S207D", "", "Check STG-29-80")
    note, query, hits = error_code.search_error_code("STG-29-80")
    assert note and query == "STG-29-80"
    assert [r["doc_id"] for r in hits] == ["log"]

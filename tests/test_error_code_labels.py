"""错误码来源、页码和换算的离线回归。只读临时镜像和测试库。"""
import re
import sqlite3
from contextlib import closing

import pytest

from src import acl, error_code


@pytest.mark.parametrize("row, expected", [
    ({"machine_model": "COMMON,NSR-S207D", "page_start": 12, "section_title": "第9页"},
     "[S207D/X4] [第 12 页]"),
    ({"machine_model": "S308F", "text": "E-5301\n■ 3-4 ■"}, "[S308F/X6] [第 3-4 页]"),
    ({"doc_name": "NSR-S307E Manual.pdf", "section_title": "第 45 页"}, "[S307E/X4] [第 45 页]"),
    ({"machine_model": "S207D,S307E", "text": "■ STG - 7 ■"}, "[S207D/X4] [S307E/X4] [STG 章第 7 页]"),
    ({"machine_model": "S208", "platform": "示例平台", "page": 1}, "[S208/示例平台] [第 1 页]"),
    ({"machine_model": "S206D", "text": "P.20-00/33"}, "[S206D/未标注] [第 20-00/33 页]"),
    ({"line": 21, "section_title": "STG #29H", "text": "80H: Example"}, "[未标注/未标注] [页码未标注]"),
])
def test_result_labels(row, expected):
    assert error_code.result_labels(row) == expected


@pytest.fixture
def manuals(tmp_path, monkeypatch):
    db = tmp_path / "fts.db"
    monkeypatch.setenv("FTS_DB_PATH", str(db))
    monkeypatch.setenv("ERROR_TEXT_DIR", str(tmp_path))
    monkeypatch.delenv("ERROR_CODE_LISTS", raising=False)
    monkeypatch.setenv("SECURITY_ENABLED", "false")
    monkeypatch.setattr(error_code, "_manual_cache", {})
    (tmp_path / "e_st_0540").write_bytes(b"#29H\nOriginal title\n  80H: Original detail\n")
    with closing(sqlite3.connect(db)) as con:
        con.executescript("""
            CREATE VIRTUAL TABLE doc_fts USING fts5(doc_id, doc_name, machine_model, section_title, text);
            CREATE TABLE doc_acl(doc_id, review_status, sec_level, category, customer, models);
        """)
        for ident, name, tag, models in (
            ("shared", "S207D S307E Error Code List", "S207D", ",S207D,S307E,"),
            ("older", "S206D S305B S306C S306D Error Code List", "S206D", ",S206D,"),
        ):
            con.execute("INSERT INTO doc_acl VALUES (?, 'approved', 3, 'oem_manual', 'none', ?)",
                        (ident, models))
            for text in (f"|29|{ident} main|\n■ STG - 11 ■", f"||FFFF**80|{ident} detail|\n■ STG - 12 ■"):
                con.execute("INSERT INTO doc_fts VALUES (?, ?, ?, 'Unit Error Code List', ?)",
                            (ident, name, tag, text))
        con.commit()
    return db


def test_lookup_converts_and_filters_each_source(manuals):
    first = error_code.lookup("NSR-S207D STG-29-80")
    assert "[S207D/X4] [页码未标注] 原文 e_st_0540" in first
    # ts_table.lookup_for_agent 仍可从原文提取报警名称。
    assert re.search(r"#29H[^）)]*[）)]：\s*(.+?)(?:\(|（|\n|$)", first).group(1) == "Original title"
    assert "[STG 章第 12 页]" in first and "shared detail" in first
    shared = error_code.lookup("STG-29-80", ["S307E"])
    assert "[S307E/X4]" in shared and "shared detail" in shared
    assert "Original" not in shared
    older = error_code.lookup("STG-29-80", "NSR-S206D")
    assert "older detail" in older and "shared" not in older and "Original" not in older
    assert "没找到" in error_code.lookup("S308F STG-29-80")


def test_lookup_never_reuses_results_across_permissions(manuals, monkeypatch):
    assert "shared detail" in error_code.lookup("STG-29-80")
    monkeypatch.setenv("SECURITY_ENABLED", "true")
    user = acl.User("u", "engineer", 3, frozenset({"cat:oem_manual", "model:S206D"}))
    token = acl.set_current_user(user)
    try:
        result = error_code.lookup("STG-29-80")
        assert "older detail" in result and "Original" not in result and "shared" not in result
        with closing(sqlite3.connect(manuals)) as con:
            con.execute("UPDATE doc_acl SET review_status='pending'")
            con.commit()
        assert "older detail" not in error_code.lookup("STG-29-80")
    finally:
        acl.reset_current_user(token)

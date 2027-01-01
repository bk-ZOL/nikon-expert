"""回填只使用临时 SQLite 和内存 Qdrant，不读取真实镜像或访问网络。"""
from contextlib import closing

import pytest
from qdrant_client import QdrantClient, models as qm

from scripts import retag_models
from src.fts_factory import create_fts_connection


@pytest.fixture
def stores(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMON_DIRS", "光刻原理")
    with closing(create_fts_connection(str(tmp_path / "fts.db"))) as con, \
            closing(QdrantClient(":memory:")) as qc:
        qc.create_collection("docs", vectors_config=qm.VectorParams(size=2, distance=qm.Distance.DOT))
        monkeypatch.setattr(qc, "create_payload_index", lambda *a, **k: pytest.fail("禁止更改索引"))
        yield con, qc, "docs", tmp_path / "mirror"


def seed(stores, name, tag, i=1, dtype="manual"):
    con, qc, collection, _ = stores
    con.execute("INSERT INTO doc_fts VALUES (?, ?, ?, ?, '章节', '正文')", (str(i), name, dtype, tag))
    con.execute("INSERT INTO doc_meta(doc_id, doc_name, doc_type, machine_model) VALUES (?, ?, ?, ?)",
                (str(i), name, dtype, tag))
    con.commit()
    payload = {"doc_name": name, "doc_type": dtype, "other": "保留"}
    if tag is not None:
        payload["machine_model"] = tag
    qc.upsert(collection, [qm.PointStruct(id=i, vector=[1., 0.], payload=payload)])


def tags(stores, i=1):
    con, qc, collection, _ = stores
    point = qc.retrieve(collection, ids=[i], with_vectors=True)[0]
    assert point.payload["other"] == "保留" and point.vector == [1., 0.]
    return (con.execute("SELECT machine_model FROM doc_fts WHERE doc_id=?", (str(i),)).fetchone()[0],
            con.execute("SELECT machine_model FROM doc_meta WHERE doc_id=?", (str(i),)).fetchone()[0],
            point.payload.get("machine_model"))


def test_preview_then_fill_common_without_reingestion(stores):
    con, _, _, mirror = stores
    folder = mirror / "光刻原理" / "我的经验库"
    folder.mkdir(parents=True)
    (folder / "S207D_现场.md").write_text("记录")
    (folder / "对焦.md").write_text("适用机型 NSR-S307E")
    seed(stores, "S207D_现场.md", "COMMON")
    seed(stores, "对焦.md", None, 2)
    seed(stores, "S207D_无镜像.pdf", "COMMON", 3)
    seed(stores, "S207D_非通用.pdf", "", 4)
    changes = con.total_changes
    schema = con.execute("PRAGMA schema_version").fetchone()

    assert retag_models.retag(*stores, common_only=True, content=True) == 3
    assert con.total_changes == changes
    assert tags(stores) == ("COMMON",) * 3
    assert tags(stores, 2) == (None,) * 3

    assert retag_models.retag(*stores, common_only=True, content=True, apply=True) == 3
    assert tags(stores) == tags(stores, 3) == ("COMMON,S207D",) * 3
    assert tags(stores, 2) == ("COMMON,S307E",) * 3
    assert tags(stores, 4) == ("",) * 3
    assert con.execute("PRAGMA schema_version").fetchone() == schema
    assert con.execute("SELECT DISTINCT section_title, text FROM doc_fts").fetchall() == [("章节", "正文")]
    assert retag_models.retag(*stores, common_only=True, content=True, apply=True) == 0


@pytest.mark.parametrize(("source", "manual"), [
    ("doc_fts", "S207D"), ("doc_meta", "S207D,SF100"), ("qdrant", "NSR-S207D,S206D"),
])
def test_manual_s207d_in_any_chunk_protects_whole_document(stores, source, manual, capsys):
    con, qc, collection, _ = stores
    name = "S307E_手册.pdf"
    seed(stores, name, "SF100")
    seed(stores, name, "COMMON", 2)
    if source == "qdrant":
        qc.set_payload(collection, {"machine_model": manual}, points=[2])
    else:
        con.execute(f"UPDATE {source} SET machine_model=? WHERE doc_id='2'", (manual,))
        con.commit()
    before = tags(stores, 2)
    assert retag_models.retag(*stores, apply=True) == 0
    assert tags(stores) == ("SF100",) * 3
    assert tags(stores, 2) == before
    assert "保护 S207D" in capsys.readouterr().out


def test_only_explicit_evidence_and_no_fault_history(stores):
    seed(stores, "无机型.pdf", "S206D")
    seed(stores, "S207D_履历.xlsx", "S206D", 2, dtype="fault_history")
    seed(stores, "S208_手册.pdf", "", 3)
    seed(stores, "S207D_履历.xlsx", "SF100", 4)
    assert retag_models.retag(*stores, apply=True) == 1
    assert tags(stores) == tags(stores, 2) == ("S206D",) * 3
    assert tags(stores, 3) == ("S208",) * 3
    assert tags(stores, 4) == ("SF100",) * 3


def test_stale_write_cannot_overwrite_new_manual_tag(stores):
    con, qc, collection, _ = stores
    seed(stores, "记录", "S207D,S206D")
    retag_models._write(con, ["doc_fts", "doc_meta"], qc, collection, "记录", {"COMMON"}, "COMMON,S307E")
    assert tags(stores) == ("S207D,S206D",) * 3


def test_failed_payload_update_rolls_back_sqlite(stores, monkeypatch):
    seed(stores, "S207D_记录.pdf", "COMMON")

    def fail(*args, **kwargs):
        raise RuntimeError("写入失败")

    monkeypatch.setattr(stores[1], "set_payload", fail)
    with pytest.raises(RuntimeError, match="写入失败"):
        retag_models.retag(*stores, common_only=True, apply=True)
    assert tags(stores) == ("COMMON",) * 3

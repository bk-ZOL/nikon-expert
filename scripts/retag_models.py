"""只回填 doc_fts、doc_meta 和 Qdrant 顶层的 machine_model，不重新入库或建索引。

  python scripts/retag_models.py --common-only --content          # 预览通用资料补标
  python scripts/retag_models.py --common-only --content --apply  # 确认后写入

不加 --common-only 时检查所有文档。不加 --content 时只看镜像路径和文件名。
故障履历每行自带机型，不动。库里没有手工标记位，任一处已有 S207D 的文档整份保护。
"""
import argparse
import os
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from dotenv import load_dotenv

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.machine_model import infer_model_multi, infer_model_for_file, normalize

try:
    import pysqlite3 as sq
except ImportError:
    import sqlite3 as sq


def _current_tags(con, tables, qc, collection):
    """按同名文档合并各段、各索引的证据，不能只取 max 或首个点。"""
    docs, history = defaultdict(set), set()

    def collect(name, dtype, tag):
        if name:
            docs[name].add(tag or "")
            if dtype == "fault_history":
                history.add(name)

    for table in tables:
        for row in con.execute(f"SELECT DISTINCT doc_name, doc_type, machine_model FROM {table}"):
            collect(*row)
    offset = None
    while True:
        points, offset = qc.scroll(collection, with_payload=["doc_name", "doc_type", "machine_model"],
                                   with_vectors=False, limit=5000, offset=offset)
        for pt in points:
            p = pt.payload or {}
            collect(p.get("doc_name"), p.get("doc_type"), p.get("machine_model"))
        if offset is None:
            break
    for name in history:
        docs.pop(name)
    return docs


def _write(con, tables, qc, collection, name, old, new):
    """只更新预览时读到的旧值，避免覆盖扫描后刚补上的手工标签。"""
    from qdrant_client import models as qm

    match_old = [qm.FieldCondition(key="machine_model", match=qm.MatchAny(any=list(old)))]
    if "" in old:
        match_old.append(qm.IsEmptyCondition(is_empty=qm.PayloadField(key="machine_model")))
    selector = qm.Filter(
        must=[qm.FieldCondition(key="doc_name", match=qm.MatchValue(value=name))],
        should=match_old,
        must_not=[qm.FieldCondition(key="doc_type", match=qm.MatchValue(value="fault_history")),
                  qm.FieldCondition(key="machine_model", match=qm.MatchValue(value=new))],
    )
    with con:
        for table in tables:
            con.execute(f"UPDATE {table} SET machine_model=? WHERE doc_name=? "
                        "AND coalesce(doc_type,'') != 'fault_history' AND coalesce(machine_model,'') != ? "
                        f"AND coalesce(machine_model,'') IN ({','.join('?' for _ in old)})",
                        (new, name, new, *old))
        qc.set_payload(collection, payload={"machine_model": new}, points=selector, wait=True)


def retag(con, qc, collection, mirror, *, content=False, common_only=False, apply=False):
    tables = ["doc_fts"]
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='doc_meta'").fetchone():
        tables.append("doc_meta")
    docs = _current_tags(con, tables, qc, collection)
    paths = defaultdict(list)
    for f in mirror.rglob("*"):
        if f.name in docs and f.is_file():
            paths[f.name].append(str(f.relative_to(mirror)))

    changed = 0
    for name, old in sorted(docs.items()):
        existing = {m for tag in old for m in normalize(tag)}
        rel = sorted(paths[name])
        new = infer_model_multi(rel, name, default="")
        if common_only and "COMMON" not in existing and "COMMON" not in normalize(new):
            continue
        why = "路径/文件名"
        if content and rel:
            new, why = infer_model_for_file(mirror / rel[0], rel, name, default="")
        if not new:
            continue  # 没有证据，不能把默认机型当成推断结果写回
        if "COMMON" in existing and "COMMON" not in normalize(new):
            new = "COMMON," + new
        if old == {new}:
            continue
        diff = f"{name}  {' | '.join(sorted(t or '(空)' for t in old))} → {new}（{why}）"
        if "S207D" in existing:
            print(f"[保护 S207D，需人工核对] {diff}")
            continue
        if (common_only or new == "COMMON") and existing - {"COMMON"}:
            continue
        print(diff)
        if apply:
            _write(con, tables, qc, collection, name, old, new)
        changed += 1
    print(f"{'已回填' if apply else '预览，待回填'} {changed} 份文档")
    return changed


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--content", action="store_true", help="读取镜像文件的内容辅助判断")
    parser.add_argument("--common-only", action="store_true", help="仅补空标签或仅有 COMMON 的通用资料")
    parser.add_argument("--apply", action="store_true", help="写入差异，不加时只预览")
    args = parser.parse_args()

    from qdrant_client import QdrantClient

    load_dotenv(".env")
    db = Path(os.getenv("FTS_DB_PATH", "./data/fts.db")).resolve().as_uri()
    url = os.getenv("QDRANT_URL", "http://127.0.0.1:6333")
    collection = os.getenv("COLLECTION_NAME", "nikon_expert_v1")
    with closing(sq.connect(db + ("?mode=rw" if args.apply else "?mode=ro"), uri=True)) as con, \
            closing(QdrantClient(url=url, timeout=300)) as qc:
        retag(con, qc, collection, Path("data/kwiki_mirror"), **vars(args))


if __name__ == "__main__":
    main()

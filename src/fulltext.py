# src/fulltext.py
# Nikon Expert — 全文搜索引擎 (Karpathy 式 grep 层)
# SQLite FTS5 + trigram 分词（中文子串匹配），零外部依赖
#
# 相对旧版的改动：
#   1. tokenize='unicode61' -> 'trigram'：unicode61 把连续汉字当成一个 token，
#      中文关键词几乎搜不到；trigram 做 3 字符子串匹配，中英文通吃。
#   2. trigram 对 <3 字符的查询词（如「漏水」「载台」）无能为力，
#      不足 3 字符的中英文词用 LIKE 做字面量匹配。
#   3. 工具可显式开启零命中 OR 降级；引擎默认仍为严格匹配。
#
# 已有数据的库请先跑 scripts/migrate_fts_trigram.py。

import os
import re
import hashlib
# 优先用 pysqlite3（自带新版 SQLite，支持 FTS5 trigram）；
# 系统 SQLite 太老（如 AlmaLinux 8 的 3.26）时靠它兜底。本地新系统则回退标准库。
try:
    import pysqlite3 as sqlite3
except ImportError:
    import sqlite3
from pathlib import Path
from typing import Optional
from dotenv import load_dotenv
from src.machine_model import split_model_query, sql_model_match

load_dotenv()

_db_path = os.getenv("FTS_DB_PATH", "./data/fts.db")
_conn: Optional[sqlite3.Connection] = None
# 每个线程一个连接（2026-10-17）：网页放开多人同时提问后，几个线程共用一个 sqlite 连接会互相干扰
import threading
_tls = threading.local()
_init_path: Optional[str] = None

OR_FALLBACK_NOTICE = "【已降级为 OR】没有记录同时包含全部关键词，已按命中词数和 BM25 排序。"
_MODEL = "COALESCE(NULLIF(doc_fts.machine_model, ''), m.machine_model, '')"


def init_fts(db_path: str = None) -> sqlite3.Connection:
    """初始化 FTS5 数据库，返回连接"""
    global _conn, _init_path
    db_path = db_path or _init_path or _db_path
    _init_path = db_path
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30)
    try:
        conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS doc_fts USING fts5(
                doc_id, doc_name, doc_type, machine_model, section_title, text,
                tokenize='trigram'
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS doc_meta (
                doc_id TEXT PRIMARY KEY,
                doc_name TEXT,
                doc_type TEXT,
                file_path TEXT,
                machine_model TEXT,
                ingested_at TEXT DEFAULT (datetime('now'))
            )
        """)
        conn.commit()
    except BaseException:
        conn.close()
        raise
    # Publish only the fully initialized connection belonging to this thread.
    _tls.conn = conn
    _conn = conn  # Legacy alias; never use this shared alias during initialization.
    return conn



def _get_conn() -> sqlite3.Connection:
    c = getattr(_tls, "conn", None)
    if c is None:
        return init_fts()
    return c


def ingest_fts(
    doc_id: str,
    doc_name: str,
    doc_type: str,
    machine_model: str,
    section_title: str,
    text: str,
    file_path: str = "",
) -> None:
    """写入一条全文记录"""
    conn = _get_conn()
    conn.execute(
        "INSERT INTO doc_fts VALUES (?, ?, ?, ?, ?, ?)",
        (doc_id, doc_name, doc_type, machine_model, section_title, text),
    )
    conn.execute(
        """INSERT OR REPLACE INTO doc_meta VALUES (?, ?, ?, ?, ?, datetime('now'))""",
        (doc_id, doc_name, doc_type, file_path, machine_model),
    )
    conn.commit()


def delete_doc_fts(doc_id: str) -> int:
    """删除指定文档的所有 FTS 记录，返回删除条数"""
    conn = _get_conn()
    cur = conn.execute("SELECT count() FROM doc_fts WHERE doc_id = ?", (doc_id,))
    count = cur.fetchone()[0]
    conn.execute("DELETE FROM doc_fts WHERE doc_id = ?", (doc_id,))
    conn.execute("DELETE FROM doc_meta WHERE doc_id = ?", (doc_id,))
    conn.commit()
    return count


def delete_doc_fts_by_name(doc_name: str) -> int:
    """按 doc_name 删除"""
    conn = _get_conn()
    cur = conn.execute("SELECT count() FROM doc_fts WHERE doc_name = ?", (doc_name,))
    count = cur.fetchone()[0]
    conn.execute("DELETE FROM doc_fts WHERE doc_name = ?", (doc_name,))
    conn.execute("DELETE FROM doc_meta WHERE doc_name = ?", (doc_name,))
    conn.commit()
    return count


# ─────────────────────────────────────────────────────────────
# 查询
# ─────────────────────────────────────────────────────────────

def _row_to_dict(r) -> dict:
    return {
        "doc_id": r[0], "doc_name": r[1], "doc_type": r[2],
        "machine_model": r[3], "section_title": r[4], "text": r[5],
        "score": r[6], "file_path": r[7],
        "source": "fts",
    }


def _quote_fts(term: str) -> str:
    """FTS5 短语。连字符、冒号、OR 等均按字面量检索。"""
    return '"' + term.replace('"', '""') + '"'


def _quote_content_fts(term: str) -> str:
    """限定在内容三列匹配，避免 machine_model 元数据列干扰正文短语和 OR 计分。"""
    return "{doc_name section_title text} : " + _quote_fts(term)


def _like_term(term: str) -> tuple:
    # LIKE 的 % 和 _ 也必须按字面量处理，避免型号中的下划线变成通配符。
    pattern = "%" + term.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
    fields = ("text", "section_title", "doc_name")
    clause = " OR ".join(f"doc_fts.{field} LIKE ? ESCAPE '!'" for field in fields)
    return f"({clause})", [pattern] * len(fields)


def _or_hits(terms: list) -> tuple:
    """对各词的命中取并集。每个词每行最多贡献一次，rank 默认即 BM25。"""
    queries, params = [], []
    for term in terms:
        if len(term) >= 3:
            queries.append("SELECT rowid AS id, rank AS score FROM doc_fts WHERE doc_fts MATCH ?")
            params.append(_quote_content_fts(term))
        else:
            # trigram 不索引短词，短词只参与命中词数，不伪造 BM25 分数。
            clause, patterns = _like_term(term)
            queries.append(f"SELECT rowid AS id, 0 AS score FROM doc_fts WHERE {clause}")
            params.extend(patterns)
    # 分词 BM25 之和等价于 MATCH OR 的 BM25。只聚合行号和分数，不复制大段原文。
    return f"""
        JOIN (
            SELECT id, COUNT(*) AS n, SUM(score) AS score
            FROM ({" UNION ALL ".join(queries)})
            GROUP BY id
        ) AS hits ON hits.id = doc_fts.rowid
    """, params


def _parse_terms(query: str) -> list:
    """保留显式引号内的短语；重复词只计算一次。"""
    terms = {}
    for phrase, word in re.findall(r'"([^"]*)"|(\S+)', query):
        term = (phrase or word).strip()
        if term:
            terms.setdefault(term.lower(), term)
    return list(terms.values())


def _search_like(terms: list, doc_type: str, machine_model: str, limit: int, user=None) -> list:
    """纯 LIKE 路径（仅用于不足 3 字符的短词或 MATCH 零命中兜底），延续负命中次数评分。"""
    from src import acl
    if not terms or limit == 0:
        return []
    conn = _get_conn()
    acl_clause, acl_params = acl.fts_acl_clause(user)
    filters, filter_params = "", []
    if doc_type:
        filters += " AND doc_fts.doc_type = ?"
        filter_params.append(doc_type)
    if machine_model:
        conn.create_function("model_match", 2, sql_model_match, deterministic=True)
        filters += f" AND model_match({_MODEL}, ?)"
        filter_params.append(machine_model)
    clauses, params = [], []
    for term in terms:
        clause, args = _like_term(term)
        clauses.append(clause)
        params.extend(args)
    occurrence = "(length(doc_fts.text) - length(replace(doc_fts.text, ?, ''))) / length(?)"
    score = "-(" + " + ".join([occurrence] * len(terms)) + ")"
    scores = [arg for term in terms for arg in (term, term)]
    sql = f"""
        SELECT doc_fts.doc_id, doc_fts.doc_name, doc_fts.doc_type,
               {_MODEL}, doc_fts.section_title, doc_fts.text,
               {score} AS score, COALESCE(m.file_path, '') AS file_path
        FROM doc_fts
        LEFT JOIN doc_meta m ON doc_fts.doc_id = m.doc_id
        WHERE {" AND ".join(clauses)}{filters}{acl_clause}
        ORDER BY score, doc_fts.rowid
        LIMIT ?
    """
    rows = conn.execute(sql, scores + params + filter_params + acl_params + [limit])
    return [_row_to_dict(row) for row in rows]


def _search_terms(
    terms: list,
    doc_type: str,
    machine_model: str,
    limit: int,
    user,
    allow_or: bool,
    *,
    like_rescue: bool = True,
    content_only: bool = False,
    or_terms: list = None,
) -> tuple:
    from src import acl
    acl_clause, acl_params = acl.fts_acl_clause(user)
    if not terms or limit == 0:
        return [], False

    conn = _get_conn()
    filters = ""
    filter_params = []
    if doc_type:
        filters += " AND doc_fts.doc_type = ?"
        filter_params.append(doc_type)
    if machine_model:
        # 连接级函数，MATCH、LIKE 和 OR 降级共用完整机型标签语义，先过滤再 LIMIT。
        conn.create_function("model_match", 2, sql_model_match, deterministic=True)
        filters += f" AND model_match({_MODEL}, ?)"
        filter_params.append(machine_model)

    def fetch(where, params, score, join="", order=""):
        sql = f"""
            SELECT doc_fts.doc_id, doc_fts.doc_name, doc_fts.doc_type,
                   {_MODEL}, doc_fts.section_title, doc_fts.text,
                   {score} AS score, COALESCE(m.file_path, '') AS file_path
            FROM doc_fts {join}
            LEFT JOIN doc_meta m ON doc_fts.doc_id = m.doc_id
            WHERE {where}{filters}{acl_clause}
            ORDER BY {order} score, doc_fts.rowid
            LIMIT ?
        """
        rows = conn.execute(sql, params + filter_params + acl_params + [limit])
        return [_row_to_dict(row) for row in rows]

    indexed = [t for t in terms if len(t) >= 3]
    literal = [t for t in terms if len(t) < 3]
    if indexed:
        clauses = ["doc_fts MATCH ?"]
        quote = _quote_content_fts if content_only else _quote_fts
        params = [" AND ".join(quote(term) for term in indexed)]
        for term in literal:
            clause, args = _like_term(term)
            clauses.append(clause)
            params.extend(args)
        results = fetch(" AND ".join(clauses), params, "bm25(doc_fts)")
    else:
        results = _search_like(terms, doc_type, machine_model, limit, user)
    fallback_terms = or_terms or terms
    if not results and allow_or and len(fallback_terms) > 1:
        join, params = _or_hits(fallback_terms)
        return fetch("1", params, "hits.score", join, "hits.n DESC,"), True
    if not results and indexed and like_rescue:
        # 引擎和单词查询保留原有的零命中 LIKE 兜底，兼容旧索引。
        results = _search_like(terms, doc_type, machine_model, limit, user)
    return results, False


def search_fts_ex(
    query: str,
    doc_type: str = None,
    machine_model: str = None,
    limit: int = 8,
    user=None,
    *,
    allow_or: bool = False,
) -> tuple[list, bool]:
    """返回 (命中列表, 是否已降级为 OR)。始终先按 AND 检索，权限与机型过滤先于 LIMIT。"""
    raw = (query or "").strip()
    if not raw:
        return [], False
    stripped, want = split_model_query(raw, machine_model)
    model_filter = ",".join(want)
    raw_terms = _parse_terms(raw)
    stripped_terms = _parse_terms(stripped)
    # 查询中含机型词（如 "pre-aligner NSR-S207D" 或 "NSR-S207D"）时：
    # 先按原始完整短语在机型过滤范围内做严格 AND；有命中说明正文明确含该型号字面量，
    # 不应丢失短语精度；若 0 命中再按剥离机型词后的关键词在机型范围内检索（兼容正文未写机型的文档）。
    if raw_terms != stripped_terms:
        strict_hits, _ = _search_terms(
            raw_terms, doc_type, model_filter, limit, user,
            allow_or=False, like_rescue=False, content_only=True,
        )
        if strict_hits:
            return strict_hits, False
    return _search_terms(
        stripped_terms, doc_type, model_filter, limit, user, allow_or,
        or_terms=raw_terms if raw_terms != stripped_terms else None,
    )


def search_fts(
    query: str,
    doc_type: str = None,
    machine_model: str = None,
    limit: int = 8,
    user=None,
    *,
    allow_or: bool = False,
) -> list:
    """兼容原有检索入口。引擎默认不放宽多词 AND 条件。"""
    results, _ = search_fts_ex(query, doc_type, machine_model, limit, user, allow_or=allow_or)
    return results


def search_fts_exact(code: str, limit: int = 8, user=None, machine_model: str = None) -> list:
    """整段按单一短语查 Error Code / 部件号，包含空格时也不拆词或降级为 OR。"""
    raw = (code or "").strip()
    if not raw:
        return []
    stripped, want = split_model_query(raw, machine_model)
    model_filter = ",".join(want)
    if stripped != raw:
        strict_hits, _ = _search_terms([raw], None, model_filter, limit, user, allow_or=False, like_rescue=False, content_only=True)
        if strict_hits:
            return strict_hits
    terms = [stripped.strip()] if stripped.strip() else []
    results, _ = _search_terms(terms, None, model_filter, limit, user, allow_or=False)
    return results


def search_error_titles(digits: str, user=None, machine_model: str = None) -> list:
    """按错误码后缀查可见的原文标题。消歧前不设 LIMIT，也不匹配正文中的引用。"""
    from src import acl
    conn = _get_conn()
    clause, params = acl.fts_acl_clause(user)
    m_clause, m_params = "", []
    if machine_model:
        conn.create_function("model_match", 2, sql_model_match, deterministic=True)
        m_clause = f" AND model_match({_MODEL}, ?)"
        m_params = [machine_model]
    rows = conn.execute(f"""
        SELECT doc_fts.doc_id, doc_fts.doc_name, doc_fts.doc_type, {_MODEL},
               doc_fts.section_title, doc_fts.text, bm25(doc_fts), COALESCE(m.file_path, '')
        FROM doc_fts LEFT JOIN doc_meta m ON doc_fts.doc_id = m.doc_id
        WHERE doc_fts.doc_type = 'error_code' AND doc_fts.section_title MATCH ?{m_clause}{clause}
        ORDER BY doc_fts.rowid
    """, [_quote_fts(digits + "H"), *m_params, *params])
    return [_row_to_dict(row) for row in rows]


def fts_status() -> dict:
    """返回 FTS 数据库状态"""
    conn = _get_conn()
    try:
        cur = conn.execute("SELECT count() FROM doc_fts")
        count = cur.fetchone()[0]
        doc_cur = conn.execute("SELECT count(DISTINCT doc_id) FROM doc_meta")
        doc_count = doc_cur.fetchone()[0]
        return {"records": count, "documents": doc_count, "status": "ok"}
    except Exception as e:
        return {"records": 0, "documents": 0, "status": str(e)}


def index_directory(dir_path: str, pattern: str = "*.md", doc_type: str = "grep_source",
                    machine_model: str = "") -> dict:
    """
    Karpathy 式批量索引：直接读文件原文写入 FTS，不向量化。
    支持通配符: "*.md", "*.txt", "*.pdf", "*.md;*.txt"（分号分隔多类型）

    返回: {"indexed": 文件数, "records": 记录数, "errors": 错误列表}
    """
    conn = _get_conn()
    results = {"indexed": 0, "records": 0, "errors": []}

    root = Path(dir_path)
    if not root.is_dir():
        results["errors"].append(f"路径不存在：{dir_path}")
        return results

    patterns = [p.strip() for p in pattern.split(";")]
    files = []
    for pat in patterns:
        files.extend(root.rglob(pat))

    seen = set()
    unique_files = []
    for f in files:
        key = str(f)
        if key not in seen:
            seen.add(key)
            unique_files.append(f)

    print(f"🔍 扫描到 {len(unique_files)} 个文件，开始索引...")

    for f in unique_files:
        try:
            f.read_bytes()
        except (OSError, IOError):
            continue

        rid = hashlib.sha256(str(f).encode()).hexdigest()[:12]
        doc_name = f.name

        suffix = f.suffix.lower()
        if suffix in (".md", ".txt", ".markdown", ".rst"):
            try:
                text = f.read_text(encoding="utf-8").strip()
            except UnicodeDecodeError:
                results["errors"].append(f"编码错误：{doc_name}")
                continue
        elif suffix == ".pdf":
            text = _extract_pdf_text(f)
            if not text:
                continue
        else:
            continue

        if not text or len(text) < 5:
            continue

        delete_doc_fts(rid)

        sections = _split_sections(text)
        for sec_title, sec_text in sections:
            if not sec_text.strip():
                continue
            ingest_fts(rid, doc_name, doc_type, machine_model, sec_title, sec_text, str(f))
            results["records"] += 1

        results["indexed"] += 1

    conn.commit()
    print(f"✅ FTS 索引完成：{results['indexed']} 文件，{results['records']} 条记录")
    return results


def clear_fts_index(doc_type: str = None) -> int:
    """清空 FTS 索引（可选按 doc_type 过滤）"""
    conn = _get_conn()
    if doc_type:
        cur = conn.execute("SELECT count() FROM doc_fts WHERE doc_type = ?", (doc_type,))
        count = cur.fetchone()[0]
        conn.execute("DELETE FROM doc_fts WHERE doc_type = ?", (doc_type,))
        conn.execute("DELETE FROM doc_meta WHERE doc_type = ?", (doc_type,))
    else:
        cur = conn.execute("SELECT count() FROM doc_fts")
        count = cur.fetchone()[0]
        conn.execute("DELETE FROM doc_fts")
        conn.execute("DELETE FROM doc_meta")
    conn.commit()
    return count


def get_indexed_paths() -> list:
    """返回已索引的目录/文件路径列表"""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT DISTINCT file_path, doc_type FROM doc_meta WHERE file_path != '' ORDER BY file_path"
    ).fetchall()
    return [{"path": r[0], "doc_type": r[1]} for r in rows]


def _split_sections(text: str) -> list:
    """按 # / ## 标题分割，短文本保持整体"""
    if len(text) < 500:
        return [("", text)]

    sections = re.split(r'^(#{1,3}\s.+)$', text, flags=re.MULTILINE)
    result = []
    current_title = ""
    current_body = ""

    for part in sections:
        if re.match(r'^#{1,3}\s', part):
            if current_body.strip():
                result.append((current_title, current_body.strip()))
            current_title = part.strip()
            current_body = ""
        else:
            current_body += part

    if current_body.strip():
        result.append((current_title, current_body.strip()))

    return result if result else [("", text)]


def _extract_pdf_text(path: Path) -> str:
    """从 PDF 提取文本（简化版，仅用于 FTS）"""
    try:
        import pymupdf4llm
        pages = pymupdf4llm.to_markdown(str(path), page_chunks=True)
        return "\n".join(p.get("text", "") for p in pages if p.get("text", "").strip())
    except Exception:
        return ""

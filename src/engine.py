# src/engine.py
# Nikon Expert — 核心引擎（FTS + 语义检索 + 路由融合 + LLM 问答）
# Karpathy (FTS/grep) + Gbrain (结构分块/元数据) + RAG (检索增强生成)

import hashlib
import json
import os
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from typing import Optional
from dotenv import load_dotenv
from src.exact_channels import (
    code_terms, extract_board_names, extract_diagram_identifiers, extract_error_codes, matches_code,
)

load_dotenv()

_engine = None


def _init_engine():
    """初始化引擎：Embedding + LLM + Qdrant + FTS"""
    global _engine
    if _engine is not None:
        return _engine

    from llama_index.core import VectorStoreIndex, StorageContext, Settings
    from llama_index.core.retrievers import VectorIndexRetriever
    from llama_index.embeddings.huggingface import HuggingFaceEmbedding
    from llama_index.llms.ollama import Ollama
    from src.model_vector import ModelQdrantVectorStore as QdrantVectorStore
    from qdrant_client import QdrantClient
    from src.fulltext import init_fts
    from src.device import get_device

    embed_path    = os.getenv("EMBED_MODEL_PATH", "./models/bge-m3")
    reranker_path = os.getenv("RERANKER_MODEL_PATH", "./models/bge-reranker-v2-m3")
    qdrant_path   = os.getenv("QDRANT_PATH", "./data/qdrant_db")
    fts_path      = os.getenv("FTS_DB_PATH", "./data/fts.db")
    collection    = os.getenv("COLLECTION_NAME", "nikon_expert_v1")
    llm_model     = os.getenv("LLM_MODEL", "qwen2.5:14b-instruct-q6_K")
    llm_url       = os.getenv("LLM_BASE_URL", "http://localhost:11434")
    top_k         = int(os.getenv("RETRIEVAL_TOP_K", "8"))
    rerank_top_n  = int(os.getenv("RERANK_TOP_N", "4"))

    # Embedding：设了 EMBED_API_KEY 默认走云端 BGE-M3 API（快、省内存，向量兼容）；
    # 否则本地 BGE-M3（零外传）。摄入子进程可用 env INGEST_EMBED=local/api 逐次覆盖
    # （上传页「向量化方式」开关，两种都在服务器跑，向量同空间兼容）。
    _has_key = bool(os.getenv("EMBED_API_KEY", "").strip())
    _choice = os.getenv("INGEST_EMBED", "").strip().lower()
    _use_api = _has_key
    if _choice == "local":
        _use_api = False
    elif _choice == "api":
        _use_api = _has_key   # 选了 API 但没配 key → 退回本地
    if _use_api:
        from src.api_embedding import APIEmbedding
        Settings.embed_model = APIEmbedding()
        print(f"⚙️  Embedding：云端 API（{Settings.embed_model.model_name}）—— 不吃本地 CPU")
    else:
        print(f"⚙️  加载 Embedding 模型（服务器本地）：{embed_path}")
        Settings.embed_model = HuggingFaceEmbedding(
            model_name=embed_path,
            max_length=512,
            device=get_device(),
        )

    # 启动默认 LLM：LLM_PROVIDER 指定云端 provider（如 deepseek）时用它，否则本地 Ollama。
    # 云端部署（无本地 Ollama）靠这个默认到可用的 API。
    _provider = os.getenv("LLM_PROVIDER", "").strip()
    if _provider and _provider not in ("ollama_local", "ollama_lan"):
        from src.providers import build_llm
        print(f"⚙️  连接 LLM（provider）：{_provider} / {llm_model}")
        Settings.llm = build_llm(_provider, llm_model)
    else:
        print(f"⚙️  连接 LLM：{llm_model} @ {llm_url}")
        Settings.llm = Ollama(
            model=llm_model,
            base_url=llm_url,
            request_timeout=float(os.getenv("LLM_REQUEST_TIMEOUT", "180")),
        )

    client = QdrantClient(url=os.getenv("QDRANT_URL")) if os.getenv("QDRANT_URL") else QdrantClient(path=qdrant_path)
    vector_store = QdrantVectorStore(client=client, collection_name=collection)
    storage_ctx  = StorageContext.from_defaults(vector_store=vector_store)
    index = VectorStoreIndex.from_vector_store(
        vector_store, storage_context=storage_ctx
    )

    retriever = VectorIndexRetriever(index=index, similarity_top_k=top_k)

    reranker = None   # 精排在 _rerank 里做（云端 bge-reranker API，失败回退 LLM），不再加载本地模型
    print(f"⚙️  重排序：{_rerank_provider()}")

    # 初始化 FTS 层 (Karpathy)
    init_fts(fts_path)
    fts_status = None
    try:
        from src.fulltext import fts_status as _fts_st
        fts_status = _fts_st()
    except Exception:
        pass
    print(f"⚙️  FTS 全文搜索：{fts_status}")

    _engine = {
        "retriever": retriever,
        "index": index,           # 供按请求构建带 ACL filter 的 retriever
        "top_k": top_k,
        "reranker": reranker,
        "client": client,
        "collection": collection,
    }
    print("✅ 引擎初始化完成（FTS + 语义双层）")
    return _engine


def get_current_model() -> str:
    from llama_index.core import Settings
    if Settings.llm is None:
        return os.getenv("LLM_MODEL", "unknown")
    return getattr(Settings.llm, "model", os.getenv("LLM_MODEL", "unknown"))


def switch_llm(model_name: str) -> None:
    from llama_index.core import Settings
    from llama_index.llms.ollama import Ollama
    Settings.llm = Ollama(
        model=model_name,
        base_url=os.getenv("LLM_BASE_URL", "http://localhost:11434"),
        request_timeout=float(os.getenv("LLM_REQUEST_TIMEOUT", "180")),
    )
    print(f"✅ LLM 已切换至：{model_name}")


# 记录当前 provider/model，供 UI 显示
_current_provider = os.getenv("LLM_PROVIDER", "ollama_local")


def get_current_provider() -> str:
    return _current_provider


def switch_provider(provider_id: str, model_name: str) -> str:
    """切换外接大脑：设置 Settings.llm 为指定 provider 的模型。
    RAG 与 Agent 两条路径都用 Settings.llm，故一次切换全局生效。
    返回给 UI 的状态文案；缺 key 等错误以 ValueError 抛出由调用方兜底。"""
    global _current_provider
    from llama_index.core import Settings
    from src.providers import build_llm, get_provider

    llm = build_llm(provider_id, model_name)   # 缺 key 会在此抛 ValueError
    Settings.llm = llm
    _current_provider = provider_id
    label = get_provider(provider_id)["label"]
    print(f"✅ LLM 已切换至：{label} / {model_name}")
    return f"{label} · {model_name}"


def ingest_okf(path: str) -> dict:
    """导入 OKF（Open Knowledge Format）目录或单个 .md，复用当前引擎的 Qdrant 连接。
    返回 {chunks, message}。"""
    from llama_index.core import StorageContext
    from llama_index.vector_stores.qdrant import QdrantVectorStore
    from src.ingestor import ingest_okf as _ingest_okf

    eng = _init_engine()
    vs = QdrantVectorStore(client=eng["client"], collection_name=eng["collection"])
    ctx = StorageContext.from_defaults(vector_store=vs)
    n = _ingest_okf(path, storage=(vs, ctx, eng["client"]))
    return {"chunks": n, "message": f"✅ OKF 导入完成：{n} 个 Chunk"}


def ingest_file(file_path: str) -> dict:
    """摄入单个上传文件（PDF / MD），使用新分块策略"""
    import gc
    import hashlib
    from llama_index.core import VectorStoreIndex, Document, StorageContext
    from llama_index.vector_stores.qdrant import QdrantVectorStore

    eng = _init_engine()
    path = Path(file_path)
    suffix = path.suffix.lower()
    rid = hashlib.sha256(str(path).encode()).hexdigest()[:12]
    doc_name = path.name

    # 去重：先删除旧数据
    from qdrant_client.models import Filter, FieldCondition, MatchValue, FilterSelector
    eng["client"].delete(
        collection_name=eng["collection"],
        points_selector=FilterSelector(
            filter=Filter(must=[FieldCondition(key="doc_name", match=MatchValue(value=doc_name))])
        ),
    )
    try:
        from src.fulltext import delete_doc_fts_by_name
        delete_doc_fts_by_name(doc_name)
    except Exception:
        pass

    if suffix == ".md":
        result = _ingest_md_file(eng, path, rid, doc_name)
    elif suffix == ".pdf":
        result = _ingest_pdf_file(eng, path, rid, doc_name)
    else:
        return {"success": False, "message": f"不支持的格式：{suffix}，仅支持 PDF / MD"}

    # 摄入成功 → 自动定级 + 写 Qdrant ACL payload（新文档即时可查，或按密级正确隐身）
    if isinstance(result, dict) and (result.get("success") or result.get("chunks")):
        try:
            from src.acl_classify import apply_doc_acl
            apply_doc_acl(doc_name)
        except Exception:
            pass
    return result


def _embed_nodes_batched(nodes, ctx, doc_name: str, batch: int = 64):
    """分批嵌入并写库，每批上报进度（供 UI 渲染真实进度条）。
    token 来自摄入子进程的环境变量 INGEST_PROGRESS_TOKEN（=ingest_queue job id）。
    分批用 index.insert_nodes；首批用构造函数（沿用原有验证过的路径）。"""
    from llama_index.core import VectorStoreIndex
    from src import ingest_progress as _p
    token = os.getenv("INGEST_PROGRESS_TOKEN")
    total = len(nodes)
    if total == 0:
        return
    _p.write(token, "嵌入向量", 0, total)
    first = nodes[:batch]
    index = VectorStoreIndex(first, storage_context=ctx, show_progress=False)
    _p.write(token, "嵌入向量", min(batch, total), total)
    for i in range(batch, total, batch):
        index.insert_nodes(nodes[i:i + batch])
        _p.write(token, "嵌入向量", min(i + batch, total), total)
    _p.write(token, "写入完成", total, total)


def _ingest_md_file(eng, path: Path, rid: str, doc_name: str) -> dict:
    import hashlib
    from llama_index.core import VectorStoreIndex, Document, StorageContext
    from llama_index.core.node_parser import SentenceSplitter
    from llama_index.vector_stores.qdrant import QdrantVectorStore
    from src.ingestor import _split_by_headings, _chunk_hash

    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return {"success": False, "message": "文件为空"}

    sections = _split_by_headings(text, max_chunk=1024)
    docs = []
    for sec_title, sec_text in sections:
        if not sec_text.strip():
            continue
        docs.append(Document(
            text=sec_text,
            metadata={
                "doc_name": doc_name, "doc_type": "obsidian_note",
                "language": "zh", "file_path": str(path),
                "doc_id": rid, "chunk_hash": _chunk_hash(sec_text),
                "section_title": sec_title,
            },
        ))
        try:
            from src.fulltext import ingest_fts
            ingest_fts(rid, doc_name, "obsidian_note", "", sec_title, sec_text, str(path))
        except Exception:
            pass

    if not docs:
        return {"success": False, "message": "未能提取到有效内容"}

    splitter = SentenceSplitter(chunk_size=512, chunk_overlap=64)
    nodes = splitter.get_nodes_from_documents(docs, show_progress=False)

    vs = QdrantVectorStore(client=eng["client"], collection_name=eng["collection"])
    ctx = StorageContext.from_defaults(vector_store=vs)
    _embed_nodes_batched(nodes, ctx, doc_name)
    return {"success": True, "message": f"✅ 摄入完成：**{doc_name}**（{len(nodes)} chunks）", "chunks": len(nodes)}


def _ingest_pdf_file(eng, path: Path, rid: str, doc_name: str) -> dict:
    import hashlib
    import pymupdf4llm
    from llama_index.core import VectorStoreIndex, Document, StorageContext
    from llama_index.core.node_parser import SentenceSplitter
    from llama_index.vector_stores.qdrant import QdrantVectorStore
    from src.ingestor import _split_by_headings, _chunk_hash
    from src import ingest_progress as _p

    _p.write(os.getenv("INGEST_PROGRESS_TOKEN"), "解析 PDF", 0, 0)
    pages = pymupdf4llm.to_markdown(str(path), page_chunks=True)
    full_text = ""
    page_map = {}
    for chunk in pages:
        text = chunk.get("text", "").strip()
        if not text:
            continue
        page = chunk.get("metadata", {}).get("page", 0) + 1
        page_map[page] = len(full_text)
        full_text += text + "\n\n"

    if not full_text.strip():
        return {"success": False, "message": "未能提取到文本，可能是纯图片 PDF"}

    def _guess_page(char_pos: int) -> int:
        best = 1
        for pg, pos in sorted(page_map.items()):
            if pos <= char_pos:
                best = pg
        return best

    _p.write(os.getenv("INGEST_PROGRESS_TOKEN"), "切块中", 0, 0)
    sections = _split_by_headings(full_text, max_chunk=1024)
    child_splitter = SentenceSplitter(chunk_size=256, chunk_overlap=32)
    all_nodes = []

    for sec_title, sec_text in sections:
        if len(sec_text.strip()) < 20:
            continue
        page = _guess_page(full_text.find(sec_text[:50]))
        pid = _chunk_hash(sec_text)
        parent = Document(
            text=sec_text,
            metadata={
                "doc_name": doc_name, "doc_type": "manual",
                "language": "en", "page_start": page,
                "machine_model": "", "chunk_type": "parent",
                "doc_id": rid, "chunk_hash": pid,
                "section_title": sec_title,
            },
        )
        all_nodes.append(parent)
        if len(sec_text) > 256:
            children = child_splitter.get_nodes_from_documents([parent], show_progress=False)
            for c in children:
                c.metadata["chunk_type"] = "child"
                c.metadata["parent_hash"] = pid
            all_nodes.extend(children)
        try:
            from src.fulltext import ingest_fts
            ingest_fts(rid, doc_name, "manual", "", sec_title, sec_text)
        except Exception:
            pass

    vs = QdrantVectorStore(client=eng["client"], collection_name=eng["collection"])
    ctx = StorageContext.from_defaults(vector_store=vs)
    _embed_nodes_batched(all_nodes, ctx, doc_name)
    return {"success": True, "message": f"✅ 摄入完成：**{doc_name}**（{len(all_nodes)} chunks）", "chunks": len(all_nodes)}


def get_kb_documents() -> list:
    from collections import Counter
    eng = _init_engine()
    doc_counts, doc_meta = Counter(), {}
    offset = None
    while True:
        try:
            points, next_offset = eng["client"].scroll(
                collection_name=eng["collection"],
                limit=500, offset=offset,
                with_payload=True, with_vectors=False,
            )
        except (ValueError, Exception):
            return []
        if not points:
            break
        for p in points:
            name = p.payload.get("doc_name", "未知")
            doc_counts[name] += 1
            if name not in doc_meta:
                fp = p.payload.get("file_path", "")
                mm = p.payload.get("machine_model", "")
                dt = p.payload.get("doc_type", "")
                doc_meta[name] = {"doc_type": dt, "location": fp or mm or "—"}
        offset = next_offset
        if next_offset is None:
            break
    return [
        {"文档名": n, "类型": doc_meta[n]["doc_type"], "位置": doc_meta[n]["location"], "Chunks": c}
        for n, c in sorted(doc_counts.items())
    ]


def delete_document(doc_name: str) -> str:
    from qdrant_client.models import Filter, FieldCondition, MatchValue, FilterSelector
    eng = _init_engine()
    eng["client"].delete(
        collection_name=eng["collection"],
        points_selector=FilterSelector(
            filter=Filter(must=[FieldCondition(key="doc_name", match=MatchValue(value=doc_name))])
        ),
    )
    try:
        from src.fulltext import delete_doc_fts_by_name
        delete_doc_fts_by_name(doc_name)
    except Exception:
        pass
    return f"✅ 已删除：**{doc_name}**"


def engine_db_status() -> dict:
    if _engine is None:
        return {"collection": "—", "points": 0, "status": "engine not initialized"}
    try:
        info = _engine["client"].get_collection(_engine["collection"])
        qdrant_pts = info.points_count
    except (ValueError, Exception):
        qdrant_pts = 0

    fts_info = {"records": 0, "documents": 0}
    try:
        from src.fulltext import fts_status
        fts_info = fts_status()
    except Exception:
        pass

    return {
        "collection": _engine.get("collection", "—"),
        "points": qdrant_pts,
        "fts_records": fts_info.get("records", 0),
        "fts_documents": fts_info.get("documents", 0),
        "status": "ok",
    }


# ── 路由融合检索（核心）──────────────────────────────────────

_DOC_ALIASES = Path(__file__).resolve().parents[1] / "data" / "doc_aliases.json"


def _doc_stem(name: str) -> str:
    """只去文件格式和末尾的 OCR 标记，保留机型、版号、卷号。"""
    name = unicodedata.normalize("NFKC", Path(name).name).casefold()
    name = re.sub(r"\.(?:pdf|docx?)$", "", name)
    name = re.sub(r"[\s._(\[【-]+(?:pdf[\s_-]*)?ocr(?:版)?[)\]】]?$", "", name)
    return re.sub(r"\s+", "", name)


def _doc_families() -> dict:
    """配置为族名 → 文件名或标题列表。无配置时仍可按同名版本、正文去重。"""
    try:
        families = json.loads(_DOC_ALIASES.read_text(encoding="utf-8"))["families"]
        return {_doc_stem(name): family for family, names in families.items() for name in names}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _dedupe_references(rows: list) -> list:
    """按排名保留首条。同一手册的独立章节仍可分别引用。"""
    aliases = _doc_families()
    names = {r.get("doc_name") or "" for r in rows}
    stems = {name: _doc_stem(name) for name in names}
    # SOP 的 PDF 有时标为 manual，DOCX 标为 sop；只要一版明确是 SOP 即可。
    sop_stems = {stems[r.get("doc_name") or ""] for r in rows
                 if r.get("doc_type") == "sop" or "sop" in (r.get("doc_name") or "").lower()}
    seen_text, seen_families, out = set(), set(), []
    for row in rows:
        stem = stems[row.get("doc_name") or ""]
        family = aliases.get(stem)
        if not family and stem and stem in sop_stems:
            family = ("sop", stem)
        text = unicodedata.normalize("NFKC", row.get("text") or "").casefold()
        # 忽略排版差异，保留正负号、小数点等有技术含义的符号。
        text = re.sub(r"[\s|#*，,。;:、]+", "", text)
        digest = hashlib.sha1(text.encode()).digest() if text else None
        if digest in seen_text or family in seen_families:
            continue
        if digest:
            seen_text.add(digest)
        if family:
            seen_families.add(family)
        out.append(row)
    return out


def _diagram_hits(identifiers: list, limit: int, user, machine_model: str = "") -> list:
    """倒排索引只定位；正文、机型和原图路径从带 ACL 与机型预过滤的 FTS 取。"""
    from src import acl, diagram_index, fulltext
    from src.machine_model import sql_model_match

    clause, params = acl.fts_acl_clause(user)
    conn = fulltext._get_conn()
    # lookup_identifiers 在空库会建表。未建索引时只走常规召回。
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='diagram_tokens'").fetchone():
        return []
    pages = diagram_index.lookup_identifiers(" ".join(identifiers), limit=limit * 4)
    if not pages:
        return []
    # 只查命中编号所在的页，避免为每个页码扫描一遍全文库。
    # 有板名时不能只靠 CN12 这样的同名局部接头认定是目标板。
    required = set(extract_board_names(" ".join(identifiers)) or identifiers)
    match = " OR ".join(f'"{token}"' for token in required)
    m_clause, m_params = "", []
    if machine_model:
        conn.create_function("model_match", 2, sql_model_match, deterministic=True)
        m_clause = f" AND model_match({fulltext._MODEL}, ?)"
        m_params = [machine_model]
    rows = conn.execute(f"""
        SELECT doc_fts.doc_id, doc_fts.doc_name, doc_fts.doc_type, {fulltext._MODEL},
               doc_fts.section_title, doc_fts.text, COALESCE(m.file_path, '')
        FROM doc_fts LEFT JOIN doc_meta m ON m.doc_id = doc_fts.doc_id
        WHERE doc_fts MATCH ? AND doc_fts.doc_type = 'circuit_diagram'{m_clause}{clause}
    """, [match, *m_params, *params])
    wanted = {(name, page) for name, _, page, _ in pages}
    by_page = {}
    for doc_id, name, kind, model, section, text, path in rows:
        page = diagram_index.page_from_section(section)
        if (name, page) not in wanted:
            continue
        # 索引可能尚未刷新，正文必须仍含完整编号（不能仅命中板名前缀）。
        if not required.intersection(extract_diagram_identifiers(text)):
            continue
        by_page[name, page] = dict(doc_id=doc_id, doc_name=name, doc_type=kind,
                                   machine_model=model, section_title=section, text=text,
                                   file_path=path, page_start=page, exact_match="diagram")
    return [by_page[name, page] for name, _, page, _ in pages if (name, page) in by_page][:limit]


def _exact_hits(codes, identifiers, limit, user, machine_model: str = ""):
    from src import fulltext

    hits = []
    for code in codes:
        for term in code_terms(code):
            try:
                kw = {'limit': limit, 'user': user}
                if machine_model:
                    kw['machine_model'] = machine_model
                rows = fulltext.search_fts_exact(term, **kw)
            except fulltext.sqlite3.Error:
                continue
            valid = [r for r in rows if matches_code(term, " ".join(
                r.get(k) or "" for k in ("doc_name", "section_title", "text")))]
            if valid:
                hits.extend(dict(row, exact_match=code) for row in valid)
                break
    if identifiers:
        try:
            hits.extend(_diagram_hits(identifiers, limit, user, machine_model=machine_model))
        except fulltext.sqlite3.Error:
            pass
    return hits


def _exact_leaders(pool: list, codes: list) -> list:
    """每个报警码和图纸通道各保留排名最高的一条。"""
    leaders = {}
    for row in pool:
        if row.get("exact_match"):
            leaders.setdefault(row["exact_match"], row)
    return [leaders[key] for key in [*codes, "diagram"] if key in leaders]


def _expanded_fts(question, limit, user, machine_model: str = ""):
    """整句、术语表和实体扩展独立于精确命中，复合提问两路都查。"""
    from src import fulltext, glossary
    from src.router import extract_key_terms

    query = question.replace("？", "").replace("?", "").strip()
    terms = glossary.expansions(question, max_terms=4) + extract_key_terms(question)[:4]
    hits = []
    for term in dict.fromkeys([query, *terms]):
        if term:
            try:
                kw = {'limit': limit if term == query else 5, 'user': user}
                if machine_model:
                    kw['machine_model'] = machine_model
                hits.extend(fulltext.search_fts(term, **kw))
            except fulltext.sqlite3.Error:
                continue
    return hits


def _retrieve_with_router(question: str, mode: str = "qa", user=None) -> tuple:
    """
    智能路由检索：分类查询 → FTS + 语义双路召回 → 融合排序
    返回: [{"doc_name", "doc_type", "text", "score", "source", ...}, ...]

    user: acl.User。security 开启时 FTS 与向量两路各自独立完成 ACL 预过滤
    （方案 4.5：两路都必须已过滤，否则融合排名失真且越权内容进上下文）。
    """
    from src.router import classify_query, get_route_weights, merge_results, is_circuit_query
    from src.machine_model import split_model_query
    from src import acl

    threshold = float(os.getenv("CONFIDENCE_THRESHOLD", "0.30"))
    top_k = int(os.getenv("RETRIEVAL_TOP_K", "8"))
    rerank_top_n = int(os.getenv("RERANK_TOP_N", "6"))
    eng = _init_engine()

    # ── 1. 查询分类
    qtype = classify_query(question)
    fts_w, sem_w = get_route_weights(qtype)

    # ── 2. FTS 检索 (Karpathy 层)
    from src.progress import report
    report("全文检索：在手册、履历里找关键词")
    keywords, want = split_model_query(question)
    machine_model = ",".join(want)
    codes = extract_error_codes(keywords)
    identifiers = extract_diagram_identifiers(keywords)
    if codes or identifiers:
        # 各线程使用自己的 FTS 连接，显式传递当前请求的身份和进度。
        with ThreadPoolExecutor(max_workers=1) as executor:
            expanded = executor.submit(
                copy_context().run, _expanded_fts, keywords, top_k, user, machine_model,
            )
            fts_results = _exact_hits(codes, identifiers, top_k, user, machine_model) + expanded.result()
    else:
        fts_results = _expanded_fts(keywords, top_k, user, machine_model)

    # ── 3. 语义检索 (Gbrain 层)：按请求注入 ACL 与机型 filter，失败则 fail-closed
    report(f"语义检索：找意思相近的资料（关键词已命中 {len(fts_results)} 条）")
    semantic_results = []
    try:
        from src import glossary
        nodes = _retrieve_semantic(eng, glossary.augment(keywords), user, top_k, want_models=want)
        semantic_results = [n for n in nodes if (n.score or 0.0) >= threshold]
    except acl.PermissionDenied:
        raise
    except Exception:
        pass

    # ── 4. 融合(RRF)：先取较大候选池，再交给 Rerank 精排
    rerank_pool = int(os.getenv("RERANK_POOL", "12"))
    pool = merge_results(fts_results, semantic_results, fts_w, sem_w,
                         top_n=len(fts_results) + len(semantic_results), query=question,
                         demote_circuit=not is_circuit_query(question))
    # 在 ACL、机型筛选后，每个报警码和图纸通道各保留最佳一条。其余照常竞争，
    # 避免同一个码的多条履历挤掉复合问题中的部件、SOP。去重先于截断，空槽由后续候选补齐。
    boards = set(extract_board_names(question))
    if boards:  # 普通关键词、向量也可能召回同前缀板卡的图页。
        pool = [r for r in pool if r.get("doc_type") != "circuit_diagram"
                or boards.intersection(extract_board_names(r.get("text")))]
    pinned = _exact_leaders(pool, codes)
    pool = _dedupe_references(pinned + [r for r in pool if r not in pinned])[:rerank_pool]

    # ── 5. Rerank 精排：把语义蹭词但不相关的挤掉，只留最相关的 rerank_top_n 条
    report(f"精排：从 {len(pool)} 条候选里挑最相关的（这一步一般要 10~20 秒）")
    merged = _rerank(question, pool, rerank_top_n)
    if pinned:
        merged = _dedupe_references(pinned + merged)[:rerank_top_n]
    return merged, qtype


def _snippet_terms(question: str) -> list:
    """先找完整错误码和图纸编号，再找部件、缩写及普通检索词。"""
    from src.router import extract_key_terms
    from src.machine_model import models_in_query

    exact = [term for code in extract_error_codes(question) for term in code_terms(code)]
    exact += extract_diagram_identifiers(question)
    words = re.findall(r"[a-zA-Z][a-zA-Z0-9-]+|[\u4e00-\u9fff]{2,}", question)
    terms = sorted(extract_key_terms(question), key=len, reverse=True)
    terms.extend(w for w in sorted(words, key=len, reverse=True) if not models_in_query(w))
    return list(dict.fromkeys(t.lower() for t in exact + terms))


def _hit_window(text: str, terms: list, size: int = 180) -> str:
    """围绕优先级最高的命中词居中开窗，靠近两端时平移，无命中沿用开头。"""
    text = text or ""
    if len(text) <= size:
        return text
    low = text.lower()
    for term in terms:
        pos = low.find(term)
        if pos >= 0:
            start = min(max(0, pos + len(term) // 2 - size // 2), len(text) - size)
            return text[start:start + size]
    return text[:size]


def _rerank_provider() -> str:
    """RERANK_PROVIDER=llm（默认，当前大脑精排）/ api（硅基流动 bge-reranker-v2-m3 免费版 + 与原名次融合）。

    2026-10-14 用 8 个现场问题对比：api 每次 0.4s、llm 8~22s；但 api 会被字面相近的词带偏
    （"reticle blind" 排出 "Reticle Resetting"），质量没有更好（llm 胜 2、api 胜 1、其余相当），所以默认仍用 llm。
    """
    p = os.getenv("RERANK_PROVIDER", "llm").lower()
    return p if p in ("api", "llm") else "llm"


def _rerank_api(question: str, candidates: list, top_n: int) -> list:
    """云端 cross-encoder 精排：每段看标题 + 命中词附近 1500 字。"""
    import httpx
    base = os.getenv("RERANK_API_BASE", os.getenv("EMBED_API_BASE", "https://api.siliconflow.cn/v1")).rstrip("/")
    key = os.getenv("RERANK_API_KEY") or os.getenv("EMBED_API_KEY", "")
    terms = _snippet_terms(question)
    docs = [f"《{c.get('doc_name', '')}》{c.get('section_title', '') or ''}\n{_hit_window(c.get('text'), terms, 1500)}"
            for c in candidates]
    with httpx.Client(timeout=float(os.getenv("RERANK_API_TIMEOUT", "15")), trust_env=False) as cli:
        r = cli.post(f"{base}/rerank", headers={"Authorization": f"Bearer {key}"},
                     json={"model": os.getenv("RERANK_API_MODEL", "BAAI/bge-reranker-v2-m3"),
                           "query": question, "documents": docs, "top_n": len(docs), "return_documents": False})
        r.raise_for_status()
        res = sorted(r.json()["results"], key=lambda x: -x["relevance_score"])
    # 融合：reranker 名次和检索阶段原名次（RRF）按 RERANK_API_WEIGHT（默认 0.6）加权，
    # 防止 reranker 被字面相近的词带偏（reticle blind / Reticle Resetting）时把原本靠前的对题资料挤掉
    w, k = float(os.getenv("RERANK_API_WEIGHT", "0.6")), 3
    rank = {x["index"]: i for i, x in enumerate(res)}
    score = {x["index"]: float(x["relevance_score"]) for x in res}
    fused = sorted(range(len(candidates)), key=lambda i: -(w / (k + rank.get(i, len(res)))
                                                        + (1 - w) / (k + i)))
    out = []
    for i in fused[:top_n]:
        c = dict(candidates[i])
        c["rerank_score"] = round(score.get(i, 0.0), 4)
        out.append(c)
    return out


def _rerank(question: str, candidates: list, top_n: int) -> list:
    """第三层 Rerank：对 RRF 候选池按"与问题的真实相关性"精排，取 top_n。

    默认用 LLM(当前大脑)精排（看命中词附近 180 字）；RERANK_PROVIDER=api 时用云端 bge-reranker-v2-m3
    （硅基流动免费版，每段看 1500 字，与原名次融合），出错回退 LLM。
    RERANK_ENABLED=false 关闭；都失败则回退 RRF 原序。
    """
    import os as _os
    if not candidates:
        return candidates
    if (_os.getenv("RERANK_ENABLED", "true").lower() in ("0", "false", "no")
            or len(candidates) <= top_n):
        return candidates[:top_n]
    if _rerank_provider() == "api":
        try:
            return _rerank_api(question, candidates, top_n)
        except Exception as e:
            print(f"⚠️  云端重排序失败，改用 LLM 精排：{type(e).__name__}: {e}")
    try:
        from llama_index.core import Settings
        if Settings.llm is None:
            return candidates[:top_n]
        terms = _snippet_terms(question)
        listing = "\n".join(
            f"[{i}] 《{c.get('doc_name', '')}》{c.get('section_title', '') or ''}："
            f"{_hit_window(c.get('text'), terms)}"
            for i, c in enumerate(candidates))
        prompt = (f"下面是检索到的资料片段。挑出对回答问题最相关的，按相关性从高到低排序，"
                  f"只输出编号（逗号分隔，最多 {top_n} 个），不要解释、不要输出别的。\n\n"
                  f"问题：{question}\n\n候选片段：\n{listing}\n\n最相关编号：")
        resp = str(Settings.llm.complete(prompt)).strip()
        import re as _re
        order, seen = [], set()
        for x in _re.findall(r"\d+", resp):
            i = int(x)
            if 0 <= i < len(candidates) and i not in seen:
                seen.add(i)
                order.append(candidates[i])
            if len(order) >= top_n:
                break
        # LLM 漏选的按 RRF 原序补齐
        for i, c in enumerate(candidates):
            if len(order) >= top_n:
                break
            if i not in seen:
                order.append(c)
        return order[:top_n] if order else candidates[:top_n]
    except Exception:
        return candidates[:top_n]


def _retrieve_semantic(eng: dict, question: str, user, top_k: int, want_models=None) -> list:
    """按请求组合 ACL 与机型过滤，失败时不回退到无权限过滤的检索。"""
    from src.model_vector import retrieve
    return retrieve(eng, question, user, top_k, want_models)


def _build_context(merged_results: list, mode: str = "qa") -> tuple:
    """从融合结果构建 LLM context、显示用 citations 和结构化 citations_data"""
    from src.machine_model import display_model

    if not merged_results:
        return "", [], [], False

    ctx_parts, citations, citations_data = [], [], []
    for i, r in enumerate(_dedupe_references(merged_results), 1):
        doc_name = r.get("doc_name", "未知文档")
        doc_type = r.get("doc_type", "")
        page     = r.get("page_start", "")
        date     = r.get("fault_date", "")
        section  = r.get("section_title", "")
        score    = r.get("score", 0)
        source   = r.get("source", "semantic")
        text     = r.get("text", "")
        file_path = r.get("file_path", "")

        # 引用格式
        if doc_type in ("manual", "circuit_diagram") and page:
            cite = f"《{doc_name}》第 {page} 页"
        elif doc_type == "manual" and section:
            cite = f"《{doc_name}》— {section}"
        elif doc_type == "fault_history" and date:
            codes = r.get("error_codes", [])
            code_str = f"[{', '.join(codes)}] " if codes else ""
            cite = f"故障履历 {code_str}{date} — {doc_name}"
        elif doc_type == "checksheet":
            row = r.get("row_index", "")
            cite = f"《{doc_name}》第 {row} 行"
        else:
            fp = r.get("file_path", "")
            cite = f"{doc_name}" + (f"（{Path(fp).parent.name}）" if fp else "")

        # 来源标注
        source_label = {"fts": "关键词", "semantic": "语义", "fts+semantic": "双引擎"}.get(source, source)
        if r.get("exact_match"):
            source_label = "图纸编号" if r["exact_match"] == "diagram" else "错误码"

        # 适用机型：优先元数据，回退从文档名里推断（很多手册名含型号）
        mm = display_model(r.get("machine_model"), doc_name)

        ctx_parts.append(
            f"[参考资料 {i}] 来源：{cite}\n适用机型：{mm}\n检索方式：{source_label}\n"
            f"内容：\n{text}\n" + "─" * 50
        )
        citations.append(f"[{i}] {cite}  ({source_label})")

        # 结构化数据供 UI 构建可点击引用按钮
        citations_data.append({
            "index": i,
            "doc_name": doc_name,
            "doc_type": doc_type,
            "file_path": file_path,
            "page": int(page) if page else None,
            "section": section,
            "source": source_label,
            "cite_text": cite,
        })

    context = "\n\n".join(ctx_parts)
    return context, citations, citations_data, True


_TOOL_LABELS = {
    "troubleshooting_lookup": "查 Troubleshooting 表",
    "error_code_lookup": "查错误码",
    "keyword_search": "关键词搜资料",
    "semantic_search": "按意思搜资料",
    "fault_history_lookup": "查故障履历",
    "inspect_diagram": "看电路图",
    "trace_connection": "在电路图里追线",
    "netlist_trace": "按线表追线",
}


def _agent_exact_context(question, history):
    """多步排查绕过快路径，先把本地精确命中作为本轮检索记录交给 Agent。"""
    from src import acl
    from src.agent import history_text
    from src.machine_model import models_in_query
    from src.router import merge_results

    codes = extract_error_codes(question)
    identifiers = extract_diagram_identifiers(question)
    if not codes and not identifiers:
        return history, []
    # 与 build_tools 一致，追问时沿用上一条用户消息指定的机型，并在精确通道召回前过滤。
    model_query = question
    if not models_in_query(question):
        model_query = next((history_text(m.get("content")) for m in reversed(history or [])
                            if m.get("role") == "user"), question)
    want_model = ",".join(models_in_query(model_query))
    hits = _exact_hits(
        codes, identifiers, int(os.getenv("RETRIEVAL_TOP_K", "8")),
        acl.get_current_user(), machine_model=want_model,
    )
    if not hits:
        return history, []
    pool = merge_results(hits, [], top_n=len(hits), query=model_query)
    leaders = _dedupe_references(_exact_leaders(pool, codes))[:3]
    if not leaders:
        return history, []
    refs = _build_context(leaders)[2]
    terms = _snippet_terms(question)
    lines = [f"《{r['doc_name']}》{r['section_title']}：{_hit_window(r['text'], terms)}" for r in leaders]
    # 仅给本次 Agent 一个检索记录副本，避免图页正文改变问题和工具的机型判断。
    record = {"role": "assistant", "content": "【本轮精确检索结果】\n" + "\n".join(lines)}
    return [*(history or []), record], refs


def _agent_query_stream(question: str, history: list = None):
    """把 ReAct agent 的事件流适配成 query_stream 的 5 元组契约。

    yield (delta, is_final, citations, citations_data, has_result)
    非 final：把「推理轨迹（工具调用/观察）+ 最终答案」作为 delta 累积显示；
    final：给出去重后的引用。
    """
    from src.agent import run_agent_sync, ReActStreamParser
    from src.progress import report

    yield "🔍 **多步排查中……**\n\n", False, [], [], True
    report("多步排查：规划排查步骤中")
    history, exact_refs = _agent_exact_context(question, history)

    parser = ReActStreamParser()
    final = None
    step = 0
    thought_open = False   # 当前这行 💭 还没换行
    answer_open = False    # 已经开始逐字输出结论

    def show(pieces):
        """把解析出的思考/结论片段变成要追加到界面上的文字。"""
        nonlocal thought_open, answer_open
        out = ""
        for kind, text in pieces:
            if kind == "thought":
                text = text.replace("\n", " ")
                if not thought_open:
                    text = text.lstrip()
                    if not text:
                        continue
                    out += "💭 "
                    thought_open = True
                out += text
            else:
                if thought_open:
                    out += "\n"
                    thought_open = False
                if not answer_open:
                    out += "\n---\n\n"
                    answer_open = True
                    report("正在输出结论")
                out += text
        return out

    def close_thought():
        nonlocal thought_open
        if thought_open:
            thought_open = False
            return "\n"
        return ""

    for ev in run_agent_sync(question, history):
        kind = ev["kind"]
        if kind == "stream":
            text = show(parser.feed(ev["delta"]))
            if text:
                yield text, False, [], [], True
            continue
        if kind == "step":
            text = show(parser.flush()) + close_thought()
            parser.reset()
            if text:
                yield text, False, [], [], True
            continue
        if kind == "tool_call":
            step += 1
            report(f"多步排查第 {step} 步：{_TOOL_LABELS.get(ev['tool'], ev['tool'])}")
            args = "，".join(f"{k}={v}" for k, v in ev["args"].items())
            yield show(parser.flush()) + close_thought() + f"🔧 `{ev['tool']}`（{args}）\n", False, [], [], True
        elif kind == "observation":
            report(f"多步排查：第 {step} 步查完，分析结果中")
            out = (ev["output"] or "").strip().replace("\n", " ")[:100]
            yield f"　↳ {out}…\n", False, [], [], True
        elif kind == "answer":
            final = ev
            tail = show(parser.flush())
            if parser.answer_started and parser.answer_text.strip():
                if tail:
                    yield tail, False, [], [], True   # 结论已经逐字输出过，不再重复贴
            else:
                text = (ev["text"] or "").strip()
                if not text:   # 模型只吐了工具调用标记（已被过滤）、没写结论
                    text = "⚠️ 这一轮没整理出结论（模型输出异常）。上面是已查到的线索，请再发一次问题。"
                prefix = "" if answer_open else close_thought() + "\n---\n\n"
                yield tail + prefix + text, False, [], [], True
        elif kind == "error":
            yield close_thought() + f"\n\n⚠️ Agent 执行出错：{ev['error']}", True, [], [], False
            return

    if final:
        # 工具已经按文件合并，保留其页码汇总，再按文档族去重并同步重编号。
        tool_refs = final["citations_data"]
        by_name = {r["doc_name"]: r for r in tool_refs}
        first = [by_name.pop(r["doc_name"], r) for r in exact_refs]
        refs = _dedupe_references(first + list(by_name.values()))
        refs = [dict(r, index=i) for i, r in enumerate(refs, 1)]
        citations = [f"[{r['index']}] {r['cite_text']}" for r in refs]
        yield "", True, citations, refs, bool(exact_refs) or final["has_result"]
    else:
        yield "\n\n⚠️ 排查中途结束，没有得出结论，请稍后重发。", True, [], [], False


def query_stream(question: str, mode: str = "qa", history: list = None, user=None):
    """流式查询：智能路由决定走多步 Agent 还是单次 RAG 快路径。

    user: acl.User。绑定到 contextvar，使 agent 工具路径深处的检索也按 ACL 过滤。
    """
    from src.prompts import KNOWLEDGE_QA_PROMPT, TROUBLESHOOTING_PROMPT, NO_RESULT_RESPONSE
    from src.router import should_use_agent
    from src.agent import history_text
    from llama_index.core import Settings
    from src import acl

    from src.error_code import annotate
    question = annotate(question)         # 贴了报警界面原文（STG - FATAL - E Detail: …）→ 注明 STG-10-17
    if user is None:                      # 上层（如 Gradio chat）可能已绑 contextvar
        user = acl.get_current_user()
    _tok = acl.set_current_user(user)
    try:
        # ── 智能路由：故障排查 / 复合问题 → 多步 Agent
        if should_use_agent(question, mode):
            yield from _agent_query_stream(question, history)
            return

        merged, qtype = _retrieve_with_router(question, mode, user=user)
        context, citations, citations_data, has_result = _build_context(merged, mode)

        if not has_result:
            yield NO_RESULT_RESPONSE, True, [], [], False
            return

        # 多轮对话历史
        history_prefix = ""
        if history:
            recent = history[-6:]
            turns = []
            for msg in recent:
                role = "工程师" if msg["role"] == "user" else "助手"
                turns.append(f"{role}：{history_text(msg.get('content'))[:400]}")
            history_prefix = "【对话历史（最近几轮）】\n" + "\n".join(turns) + "\n\n"

        prompt_tmpl = TROUBLESHOOTING_PROMPT if mode == "troubleshoot" else KNOWLEDGE_QA_PROMPT
        final_prompt = prompt_tmpl.format(context=context, query=history_prefix + question)

        from src.progress import report
        report(f"整理答案：参考 {len(citations)} 份资料，生成回答中")
        first = True
        for token in Settings.llm.stream_complete(final_prompt):
            if first:
                report("正在输出答案")
                first = False
            yield token.delta, False, [], [], True

        yield "", True, citations, citations_data, True
    finally:
        acl.reset_current_user(_tok)


def query(question: str, mode: str = "qa", user=None) -> dict:
    """执行一次完整查询（非流式）"""
    from src.prompts import KNOWLEDGE_QA_PROMPT, TROUBLESHOOTING_PROMPT, NO_RESULT_RESPONSE
    from llama_index.core import Settings
    from src import acl

    _tok = acl.set_current_user(user)
    try:
        merged, qtype = _retrieve_with_router(question, mode, user=user)
    finally:
        acl.reset_current_user(_tok)
    context, citations, citations_data, has_result = _build_context(merged, mode)

    if not has_result:
        return {"answer": NO_RESULT_RESPONSE, "citations": [], "citations_data": [], "retrieved": 0, "has_result": False}

    prompt_tmpl = TROUBLESHOOTING_PROMPT if mode == "troubleshoot" else KNOWLEDGE_QA_PROMPT
    final_prompt = prompt_tmpl.format(context=context, query=question)
    response = Settings.llm.complete(final_prompt)

    return {
        "answer": str(response),
        "citations": citations,
        "citations_data": citations_data,
        "retrieved": len(merged),
        "has_result": True,
        "query_type": qtype,
    }

"""机型过滤与 ACL 同时下推到 Qdrant，不改向量或索引结构。"""
from llama_index.core.retrievers import VectorIndexRetriever
from llama_index.vector_stores.qdrant import QdrantVectorStore
from qdrant_client import models as qm

from src import acl, machine_model as mm


class ModelQdrantVectorStore(QdrantVectorStore):
    def parse_to_query_result(self, response):
        """回填只更新顶层标签，覆盖 LlamaIndex 从旧 _node_content 还原的值。"""
        result = super().parse_to_query_result(response)
        for point, node in zip(response, result.nodes):
            payload = point.payload or {}
            if "machine_model" in payload:
                node.metadata["machine_model"] = payload["machine_model"]
        return result


def _model_filter(want):
    # 未建全文索引时 MatchText 是区分大小写的子串匹配，也能命中 NSR- 前缀及逗号多标签。
    terms = set()
    for model in want:
        for alias in mm.tag_aliases(model):
            terms.update((alias, alias.lower(), alias.capitalize(), alias.capitalize().swapcase()))
    return qm.Filter(should=[
        qm.IsEmptyCondition(is_empty=qm.PayloadField(key="machine_model")),
        # 仅纯 COMMON 可通用，COMMON,S307E 等仍须命中所查机型，避免挤占候选。
        qm.FieldCondition(key="machine_model", match=qm.MatchAny(any=["", "COMMON", "common", "Common"])),
        *(qm.FieldCondition(key="machine_model", match=qm.MatchText(text=t)) for t in sorted(terms)),
    ])


def retrieve(eng, question, user, top_k, want_models=None):
    """保留原有权限预过滤。点名机型时扩大候选并按完整标签复核，再截取 top_k。"""
    qfilter = acl.build_qdrant_filter(user)
    want = want_models or mm.models_in_query(question)
    if want:
        models = _model_filter(want)
        qfilter = qm.Filter(must=[qfilter, models]) if qfilter is not None else models
    elif qfilter is None:
        return eng["retriever"].retrieve(question)

    retriever = VectorIndexRetriever(
        index=eng["index"],
        similarity_top_k=top_k * 4 if want else top_k,
        vector_store_kwargs={"qdrant_filters": qfilter},
    )
    nodes = retriever.retrieve(question)
    if not want:
        return nodes
    return [n for n in nodes if mm.matches_query_models(n.metadata.get("machine_model"), want)][:top_k]

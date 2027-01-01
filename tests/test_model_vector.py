"""内存 Qdrant + 固定查询向量，覆盖实际 LlamaIndex 反序列化和过滤路径。"""
import pytest
from llama_index.core import VectorStoreIndex
from llama_index.core.embeddings import MockEmbedding
from llama_index.core.schema import TextNode
from llama_index.core.vector_stores.utils import node_to_metadata_dict
from qdrant_client import QdrantClient, models as qm

from src import acl
from src.model_vector import ModelQdrantVectorStore, retrieve


@pytest.fixture
def make_engine(monkeypatch):
    monkeypatch.setenv("SECURITY_ENABLED", "false")
    client = QdrantClient(":memory:")
    client.create_collection("manuals", vectors_config=qm.VectorParams(size=2, distance=qm.Distance.DOT))
    store = ModelQdrantVectorStore(client=client, collection_name="manuals", index_doc_id=False)

    def build(tags, overrides=None):
        # 按输入顺序严格递减，overrides 模拟仅更新顶层 payload 的元数据回填。
        points = []
        for i, tag in enumerate(tags):
            metadata = {"machine_model": tag} if tag is not None else {}
            payload = node_to_metadata_dict(TextNode(text=str(i), metadata=metadata))
            payload.update(review_status="approved", sec_level=3, category="oem_manual",
                           customer="none", models=["S207D"])
            payload.update((overrides or {}).get(i, {}))
            points.append(qm.PointStruct(id=i, vector=[1.0 / (i + 1), 0.0], payload=payload))
        client.upsert("manuals", points)
        index = VectorStoreIndex.from_vector_store(store, embed_model=MockEmbedding(embed_dim=2))
        return {"index": index, "retriever": index.as_retriever(similarity_top_k=8)}

    yield build
    client.close()


@pytest.mark.parametrize("model,similar", [("S207D", "S207D2"), ("S208", "S2080")])
def test_model_prefilter_then_exact_match_before_top_k(make_engine, model, similar):
    # 纯后置过滤会被 40 个异机型占满；仅 MatchText 会误收相似标签。
    eng = make_engine(["COMMON,S307E"] * 40 + [similar] * 9 + [f"{model},S206D"] * 10)
    nodes = retrieve(eng, f"NSR-{model} encoder", None, 8)
    assert [n.get_content() for n in nodes] == [str(i) for i in range(49, 57)]


def test_history_model_legacy_tags_and_untagged(make_engine):
    eng = make_engine(["S307E", "S206D,NSR-S207D", "nsr-s207d", "S207d", "COMMON", "", None])
    nodes = retrieve(eng, "encoder", None, 8, want_models=["S207D"])
    assert [n.get_content() for n in nodes] == ["1", "2", "3", "4", "5", "6"]


def test_machine_ids_and_family_aliases(make_engine):
    eng = make_engine(["SEB10", "SEI1", "NSR-S208D", "S205C", "S207D,S307E"])
    assert [n.get_content() for n in retrieve(eng, "SEI3", None, 8)] == ["1", "4"]
    assert [n.get_content() for n in retrieve(eng, "S206D/S208", None, 8)] == ["2", "3"]


def test_top_level_retag_overrides_serialized_node(make_engine):
    eng = make_engine(["S308F", "S207D"], {
        0: {"machine_model": "COMMON,S207D"}, 1: {"machine_model": "S308F"},
    })
    nodes = retrieve(eng, "S207D", None, 8)
    assert [n.metadata["machine_model"] for n in nodes] == ["COMMON,S207D"]
    nodes = retrieve(eng, "encoder", None, 8)
    assert [n.metadata["machine_model"] for n in nodes] == ["COMMON,S207D", "S308F"]


def test_model_filter_intersects_acl(make_engine, monkeypatch):
    monkeypatch.setenv("SECURITY_ENABLED", "true")
    eng = make_engine(["S207D", "S207D", "S308F", "S207D,S206D"], {
        0: {"review_status": "pending"}, 1: {"models": ["S206D"]},
    })
    user = acl.User(uid="u", role="engineer", clearance=3,
                    active_scopes=frozenset({"cat:oem_manual", "model:S207D"}))
    assert [n.get_content() for n in retrieve(eng, "S207D", user, 1)] == ["3"]
    assert [n.get_content() for n in retrieve(eng, "encoder", user, 8)] == ["2", "3"]
    assert [n.get_content() for n in retrieve(eng, "S207D", acl.SYSTEM_USER, 8)] == ["0", "1", "3"]
    with pytest.raises(acl.PermissionDenied):
        retrieve(eng, "S207D", None, 8)

"""离线调用 MCP 和智能体工具，只访问临时 FTS 库，关闭模型与网络探测。"""
import pytest

import mcp_server
from src import fulltext, glossary, tools


@pytest.fixture
def agent(fts_db, monkeypatch):
    monkeypatch.setattr(tools, "_vision_available", lambda: False)
    monkeypatch.setattr(glossary, "expansions", lambda *a, **k: [])
    collector = tools.SourceCollector()
    functions = tools.build_tools(collector, question="S207D")
    return {t.metadata.name: t.fn for t in functions}, collector


def test_big_table_both_error_tools_preserve_header_description_and_action(agent):
    functions, collector = agent
    header = "| Error Code | Description | Action |\n|---|---|---|\n"
    target = "| ALG-F4205107 | " + "Signal check. " * 85 + "| Check connection. |"
    text = header + "| old | before | skip |\n" * 150 + target + "\n" + "| new | after | skip |\n" * 150
    fulltext.ingest_fts("book", "List", "manual", "S207D", "Unit Error Code List", text)
    for output in (mcp_server.nikon_search_error_code("ALG-F4205107"),
                   functions["error_code_lookup"]("ALG-F4205107")):
        assert "\n" + header in output and output.count(header) == 1
        assert target in output.splitlines()
        assert len(output) < len(text)
    assert collector.citations_data()[0]["doc_name"] == "List"


def test_mcp_hyphens_strict_then_marked_fallback(fts_db):
    fulltext.ingest_fts("one", "Both", "manual", "S207D", "Parts",
                        "padding " * 500 + "NSR-S207D for pre-aligner adjustment")
    fulltext.ingest_fts("two", "Single", "manual", "S207D", "Parts", "pre-aligner")
    for term in ("pre-aligner", "NSR-S207D", "pre-aligner NSR-S207D"):
        output = mcp_server.nikon_search(term, doc_type="manual", machine_model="S207D")
        assert "降级" not in output and "Search error" not in output
        assert "NSR-S207D for pre-aligner adjustment" in output
    assert "Single" not in output
    output = mcp_server.nikon_search("pre-aligner NSR-S207D missing", limit=1)
    assert "降级" in output.splitlines()[0] and "OR" in output.splitlines()[0]
    assert "Both" in output and "Single" not in output
    empty = mcp_server.nikon_search("unseen absent")
    assert "降级" in empty.splitlines()[0] and "No results" in empty


@pytest.mark.parametrize("tool", ["keyword_search", "fault_history_lookup"])
def test_agent_keyword_tools_mark_fallback_and_focus_matches(agent, tool):
    functions, collector = agent
    fulltext.ingest_fts("log", "Log", "fault_history", "S207D", "Parts",
                        "x" * 2000 + "pre-aligner signal check")
    output = functions[tool]("pre-aligner missing")
    assert "降级" in output.splitlines()[0] and "OR" in output.splitlines()[0]
    assert "pre-aligner signal check" in output
    assert collector.citations_data()[0]["source"] == tool


@pytest.mark.parametrize("field", ["WLSP-F4-21", "WL-F4-21", "F3-47", "RLSP-F3-47"])
def test_both_tools_resolve_unit_codes(agent, field):
    functions, collector = agent
    fulltext.ingest_fts("wl", "WL", "error_code", "S207D", "WL #8800F421H Test", "WL original")
    fulltext.ingest_fts("rl", "RL", "error_code", "S207D", "RL #A123F347H Test", "RL original")
    expected = "WL" if field.startswith("WL") else "RL"
    for output in (mcp_server.nikon_search_error_code(field), functions["error_code_lookup"](field)):
        assert f"{expected} original" in output and "4000" not in output
    assert collector.citations_data()[0]["doc_name"] == expected


def test_both_tools_request_disambiguation_without_citing_a_guess(agent):
    functions, collector = agent
    fulltext.ingest_fts("wl", "WL", "error_code", "S207D", "WL #8100F037H Test", "WL original")
    fulltext.ingest_fts("rl", "RL", "error_code", "S207D", "RL #8200F037H Test", "RL original")
    for output in (mcp_server.nikon_search_error_code("F037", limit=1),
                   functions["error_code_lookup"]("F0-37")):
        assert "候选" in output and "WL-8100F037" in output and "RL-8200F037" in output
        assert "original" not in output and "4000" not in output
    assert not collector.has_any()


def test_agent_filters_model_before_choosing_candidate(agent):
    functions, _ = agent
    fulltext.ingest_fts("wl", "WL", "error_code", "S207D", "WL #8100F037H Test", "WL original")
    fulltext.ingest_fts("rl", "RL", "error_code", "S206D", "RL #8200F037H Test", "RL original")
    output = functions["error_code_lookup"]("F037")
    assert "WL original" in output and "RL" not in output


def test_mcp_nikon_search_keeps_1200_char_window(fts_db):
    body = "A" * 1000 + " TARGET_KEYWORD " + "B" * 1000
    fulltext.ingest_fts("wide", "WideDoc", "manual", "S207D", "Spec", body)
    output = mcp_server.nikon_search("TARGET_KEYWORD", doc_type="manual", machine_model="S207D")
    snippet = output.splitlines()[4]
    assert "TARGET_KEYWORD" in snippet
    assert len(snippet) == 1200

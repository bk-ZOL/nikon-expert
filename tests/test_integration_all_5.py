"""5 条分支跨模块联合回归：验证共享文件融合后的叠加交互场景。"""
from contextlib import closing
from types import SimpleNamespace

from openpyxl import Workbook

import mcp_server
from scripts.feishu_client import parse_worklog
from src import audit, diagram_index, engine, fulltext, glossary, tools, ts_table, worklog_sync
from src.text_focus import ERROR_SNIPPET_CHARS, SEARCH_SNIPPET_CHARS


def test_error_code_channel_combines_model_prefilter_disambiguation_labels_and_focus(fts_db, monkeypatch):
    """分支 3 + 分支 5：32 条异机型干扰下，4 位单元码仍召回前过滤、唯一解析、带机型/页码标签并居中开窗。"""
    for i in range(32):
        fulltext.ingest_fts(f"other-{i}", f"S308F_Err_{i}", "error_code", "S308F",
                            f"WL #{8800 + i:04X}F421H Other", "S308F WL F421 interference")
    body = ("prefix " * 260) + "■ WL - 19 ■ WL #8800F421H TARGET_WL_F421_ACTION check cable " + ("suffix " * 260)
    fulltext.ingest_fts("target-wl", "S207D_Err_WL", "error_code", "S207D",
                        "WL #8800F421H Stage Sensor", body)

    monkeypatch.setattr(tools, "_vision_available", lambda: False)
    monkeypatch.setattr(glossary, "expansions", lambda *a, **k: [])

    mcp_out = mcp_server.nikon_search_error_code("S207D WLSP-F4-21", limit=6)
    assert "8800F421" in mcp_out
    assert "[S207D/X4]" in mcp_out and "[WL 章第 19 页]" in mcp_out
    assert "TARGET_WL_F421_ACTION" in mcp_out
    assert "S308F" not in mcp_out
    assert len(mcp_out) < len(body)

    collector = tools.SourceCollector()
    fns = {t.metadata.name: t.fn for t in tools.build_tools(collector, question="S207D 报 WLSP-F4-21 怎么处理")}
    agent_out = fns["error_code_lookup"]("WLSP-F4-21")
    assert "8800F421" in agent_out
    assert "[S207D/X4]" in agent_out and "[WL 章第 19 页]" in agent_out
    assert "TARGET_WL_F421_ACTION" in agent_out
    assert "S308F" not in agent_out
    assert ERROR_SNIPPET_CHARS == 1600


def test_mcp_search_combines_model_prefilter_or_fallback_common_and_1200_window(fts_db):
    """分支 3 + 分支 5：召回前排异机型 + OR 降级标注 + COMMON 保留 + 1200 字居中开窗不回退。"""
    assert SEARCH_SNIPPET_CHARS == 1200
    for i in range(32):
        fulltext.ingest_fts(f"x6-{i}", f"S308F_Manual_{i}", "manual", "S308F",
                            "Pre-Aligner", "pre-aligner S308F calibration")
    long_text = ("A" * 700) + " pre-aligner FOCUS_MARKER_1200 " + ("B" * 700)
    fulltext.ingest_fts("s207", "S207D_Manual", "manual", "S207D", "Pre-Aligner", long_text)
    fulltext.ingest_fts("common", "Common_Manual", "manual", "COMMON", "Pre-Aligner",
                        "general pre-aligner check")

    output = mcp_server.nikon_search("S207D pre-aligner missing", doc_type="manual", limit=6)
    assert output.splitlines()[0].startswith("【已降级为 OR】")
    assert "S207D_Manual" in output and "Common_Manual" in output
    assert "S308F_Manual" not in output
    assert "Model: S207D" in output and "Model: COMMON" in output
    assert "FOCUS_MARKER_1200" in output
    s207_block = output.split("S207D_Manual")[1].split("Common_Manual")[0]
    assert len(s207_block) > 900


def test_router_diagram_prefilters_model_blocks_wrong_board_and_dedupes_sop(fts_db, monkeypatch):
    """分支 4 + 分支 5：电路图精确通道召回前按机型过滤、屏蔽同前缀板卡并按文档族去重 SOP。"""
    import os
    monkeypatch.setattr(diagram_index, "_DB", os.environ["FTS_DB_PATH"])
    diagram_index._ensure_tables(fts_db)
    fulltext.ingest_fts("d-308", "S308F_Circuit.pdf", "circuit_diagram", "S308F",
                        "第 10 页", "IU-DRV1-X4P CN12 -> S308F_TARGET")
    fulltext.ingest_fts("d-207", "S207D_Circuit.pdf", "circuit_diagram", "S207D",
                        "第 12 页", "IU-DRV1-X4P CN12 -> S207D_TARGET")
    fulltext.ingest_fts("d-wrong-board", "S207D_Circuit.pdf", "circuit_diagram", "S207D",
                        "第 15 页", "IU-PWR2-X4P CN12 -> WRONG_BOARD")
    fulltext.ingest_fts("sop-pdf", "SOP_Stage_Cal.pdf", "manual", "S207D",
                        "第 1 页", "CN12 IU-DRV1-X4P 校准步骤")
    fulltext.ingest_fts("sop-docx", "SOP_Stage_Cal.docx", "sop", "S207D",
                        "第 1 页", "CN12 IU-DRV1-X4P 校准步骤（Word 版）")

    for tok, dname, pg in [
        ("IU-DRV1-X4P", "S308F_Circuit.pdf", 10),
        ("CN12", "S308F_Circuit.pdf", 10),
        ("IU-DRV1-X4P", "S207D_Circuit.pdf", 12),
        ("CN12", "S207D_Circuit.pdf", 12),
        ("IU-PWR2-X4P", "S207D_Circuit.pdf", 15),
        ("CN12", "S207D_Circuit.pdf", 15),
    ]:
        fts_db.execute(
            "INSERT INTO diagram_tokens(token, doc_name, doc_type, page) VALUES (?,?,?,?)",
            (tok, dname, "circuit_diagram", pg),
        )
    fts_db.commit()

    monkeypatch.setenv("RERANK_ENABLED", "false")
    monkeypatch.setattr(engine, "_init_engine", lambda: {"top_k": 8})
    monkeypatch.setattr(engine, "_retrieve_semantic", lambda *a, **kw: [
        SimpleNamespace(metadata={"doc_id": "d-wrong-board", "doc_name": "S207D_Circuit.pdf",
                                  "doc_type": "circuit_diagram", "machine_model": "S207D",
                                  "section_title": "第 15 页", "page_start": "15"},
                        score=0.95, get_content=lambda: "IU-PWR2-X4P CN12 -> WRONG_BOARD"),
    ])

    results, qtype = engine._retrieve_with_router("S207D IU-DRV1-X4P CN12 接哪")
    assert qtype == "exact"
    names = [r["doc_name"] for r in results]
    assert "S207D_Circuit.pdf" in names
    assert "S308F_Circuit.pdf" not in names
    assert all("WRONG_BOARD" not in (r.get("text") or "") for r in results)
    assert sum(1 for n in names if n.startswith("SOP_Stage_Cal")) <= 1
    assert any(r.get("exact_match") == "diagram" and r["doc_name"] == "S207D_Circuit.pdf" for r in results)


def test_worklog_sync_preserves_s207d_vs_s307e_separation_and_isolation(tmp_path, monkeypatch):
    """分支 2 + 分支 5：同事履历提炼在 NE-001 拆机型后，S207D 与 S307E 各自独立归档且待审不外泄。"""
    db = str(tmp_path / "ts.db")
    monkeypatch.setenv("TS_TABLE_DB", db)
    monkeypatch.setattr(ts_table, "DB", db)
    monkeypatch.setenv("FTS_DB_PATH", str(tmp_path / "fts.db"))
    monkeypatch.setenv("SECURITY_ENABLED", "false")
    monkeypatch.setattr(audit, "log", lambda *a, **k: None)
    monkeypatch.setattr(ts_table, "_llm", lambda *a, **k: (_ for _ in ()).throw(AssertionError("禁止调模型")))

    xls = tmp_path / "Documents" / "01_项目" / "测试项目" / "双机型履历.xlsx"
    xls.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "调机履历表"
    ws.append(["日期", "机台型号", "Parf", "负责人", "装机阶段", "作业名称", "作业信息",
               "故障信息 （故障代码写全）", "问题是否解决", "最终问题原因", "备件料号及型号",
               "状态 （Open/Close/pending）", "备注"])
    ws.append(["2026-01-05", "NSR-S207D", "SN-207", "A", "调试", "激光", "更换 207 模块恢复",
               "F3 80350092", "已解决", "207 模块故障", "P-207", "Close", ""])
    ws.append(["2026-01-05", "NSR-S307E", "SN-307", "B", "调试", "激光", "更换 307 模块恢复",
               "F3 80350092", "已解决", "307 模块故障", "P-307", "Close", ""])
    wb.save(xls)
    wb.close()

    report = worklog_sync.sync_worklogs([xls.parents[1]])
    assert report["errors"] == [] and report["queued"] == 2
    with closing(ts_table._conn()) as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM ts_entries ORDER BY id")]
    assert {r["machine"] for r in rows} == {"S207D", "S307E"}
    assert "207 模块" not in ts_table.lookup_for_agent("80350092", None)
    assert "307 模块" not in ts_table.lookup_for_agent("80350092", None)
    ts_table.confirm_entries("admin", [r["id"] for r in rows])
    out_207 = ts_table.lookup_for_agent("80350092", None, want_models=["S207D"])
    out_307 = ts_table.lookup_for_agent("80350092", None, want_models=["S307E"])
    assert "207 模块" in out_207 and "307 模块" not in out_207
    assert "307 模块" in out_307 and "207 模块" not in out_307


def test_ne010_feishu_separators_present_in_integration():
    """分支 1：验证 NE-010 飞书日期后接 · / ： / : / 紧凑 8 位日期在集成分支无损保留。"""
    sample = "\n".join([
        "2026-12-20·检查光轴完成", "细节 A",
        "2026.12.21：复测套刻通过", "细节 B",
        "2026/12/22:处理告警记录", "细节 C",
        "20261223 收尾确认归档", "细节 D",
    ])
    entries = parse_worklog(sample)
    assert [e["date"] for e in entries] == ["2026-12-20", "2026-12-21", "2026-12-22", "2026-12-23"]

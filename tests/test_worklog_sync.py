"""合成履历 → 现有 TS 库。所有文件、库和 CLI 配置都在 pytest 临时目录。"""
import json
import os
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from zipfile import ZipFile

import pytest
from openpyxl import Workbook

from src import acl, acl_classify, audit, ts_table, worklog_sync
from src.worklog_extract import classify
from src.worklog_xlsx import WorklogRow


HEAD = ["日期", "机台型号", "Parf", "负责人", "装机阶段", "作业名称", "作业信息",
        "故障信息 （故障代码写全）", "问题是否解决", "最终问题原因", "备件料号及型号",
        "状态 （Open/Close/pending）", "备注"]
ALARM = "F3 80350092 / G20 laser 1700"
OPEN = WorklogRow("调机履历表", 2, date="2026-01-03", model="NSR-S307E", sn="TEST-01",
                  owner="A", task="激光调试", content="重启无效", fault=ALARM, resolved="未解决", status="Open")
CLOSE = replace(OPEN, row=3, date="2026-01-04", content="更换 controller module 后恢复",
                cause="控制板损坏", parts="TEST-PART", resolved="已解决", status="Close")


def write(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    wb.active.title = "Schedule"
    wb.active.append(["日期", "负责人", "进度"])
    sheet = wb.create_sheet("调机履历表")
    sheet.append(HEAD)
    for r in rows:
        sheet.append([r.date, r.model, r.sn, r.owner, r.stage, r.task, r.content, r.fault,
                      r.resolved, r.cause, r.parts, r.status, r.remarks])
    wb.save(path)
    wb.close()


@pytest.fixture
def project(tmp_path, monkeypatch):
    db = str(tmp_path / "ts.db")
    monkeypatch.setenv("TS_TABLE_DB", db)
    monkeypatch.setattr(ts_table, "DB", db)
    monkeypatch.setenv("FTS_DB_PATH", str(tmp_path / "fts.db"))
    monkeypatch.setenv("SECURITY_ENABLED", "false")
    monkeypatch.setattr(audit, "log", lambda *args, **kwargs: None)
    monkeypatch.setattr(ts_table, "_llm", lambda *args, **kwargs: pytest.fail("禁止调用模型"))
    return tmp_path / "Documents" / "01_项目" / "项目甲" / "合成履历.xlsx"


def sync(project):
    report = worklog_sync.sync_worklogs([project.parents[1]])
    assert report["errors"] == []
    return report


def queue():
    return ts_table.pending_queue(admin=True, origin="field")


def case(e):
    [detail] = ts_table.entry_detail(e["id"], admin=True)["cases"]
    return detail


@pytest.mark.parametrize("fault,task,content", [
    ("无", "", "等气瓶"), ("无异常", "例行作业", "常规维护"), ("", "", "培训"),
    ("正常", "常规检查", "一切正常"), ("—", "搬运", "等待气瓶"),
    ("培训", "", "更换控制器后恢复"), ("N/A", "", "备件借用"),
    ("无故障", "日常清洁", "重启正常"), ("", "例行作业", "无异常"),
])
def test_ignore_routine_even_with_close_columns(fault, task, content):
    assert classify(replace(CLOSE, fault=fault, task=task, content=content)) is None


@pytest.mark.parametrize("changes", [
    {"status": "Open"}, {"status": "pending"}, {"status": ""}, {"resolved": "未解决"},
    {"resolved": "否"}, {"resolved": ""}, {"cause": "待查"}, {"cause": "未知"},
    {"cause": "疑似接触不良"}, {"cause": ""}, {"cause": "N/A"},
    {"content": "更换模块无效"}, {"content": "更换模块后，仍未恢复"},
    {"content": "更换控制板", "remarks": "复测失败，待处理"},
    {"content": "计划更换控制板"}, {"content": "检查激光器参数"}, {"content": "恢复正常"},
    {"content": "重启，故障依旧"}, {"content": "更换无效，观察中"},
    {"content": "暂时恢复，建议更换控制器"}, {"content": "未更换控制器"},
    {"content": "更换模块后无明显改善"}, {"content": "更换模块后故障依然存在"},
    {"content": "更换模块，问题未排除"}, {"content": "更换模块后未见好转"},
    {"content": "更换后测试中"}, {"content": "重新检查通过"}, {"cause": "找不到原因"},
    {"cause": "未发现"}, {"cause": "已修复"}, {"cause": ALARM}, {"cause": "80350092"},
    {"cause": "未解决"}, {"content": "更换模块无果"}, {"content": "重启未生效"},
    {"content": "未重启"}, {"content": "已修复"}, {"content": "更换"},
    {"content": "更换模块后无法恢复"}, {"content": "更换模块后问题还在"},
    {"content": "更换模块不起效"}, {"content": "更换模块，问题反复"}, {"content": "重启，未缓解"},
])
def test_attempts_and_conflicts_never_become_solutions(changes):
    f = classify(replace(CLOSE, **changes))
    assert f.status in ("Open", "Pending") and f.solution == ""


def test_action_extraction():
    f = classify(replace(CLOSE, content="重启，仍未恢复；重插接头无效，最终更换控制板后正常",
                         resolved=" 是 ", status="CLOSED"))
    assert f.solution == "更换控制板后正常"
    assert f.failed == ["重启，仍未恢复", "重插接头无效"]
    assert classify(replace(CLOSE, fault="STG - FATAL - E Detail: 60730410 FFF0FE17")).codes == ["STG-10-17"]
    recovered = classify(replace(CLOSE, fault="", content="报警 8712，更换模块，重新检查通过，复测无异常"))
    assert recovered.solution == "更换模块" and recovered.codes == ["8712"]


def test_incremental_cross_day_with_blank_fault_and_review(project, monkeypatch):
    write(project, OPEN)
    assert sync(project)["Open"] == 1
    assert queue() == []
    with closing(ts_table._conn()) as c:
        assert c.execute("SELECT count(*) FROM ts_cases").fetchone()[0] == 0
    touched = []

    def count(row):
        touched.append(row.date)
        return classify(row)

    monkeypatch.setattr(worklog_sync, "classify", count)
    # 次日更新时，记录改为倒序，未复述报码。前一日仍能参与关联。
    write(project, replace(CLOSE, fault=""), OPEN)
    report = sync(project)
    assert (report["queued"], report["skipped"], touched) == (1, 1, [CLOSE.date])
    [entry] = queue()
    assert entry["origin"] == "field" and entry["machine"] == "S307E"
    assert entry["unit"] == "Laser" and entry["match_key"] == "80350092"
    assert "同表唯一未结项" in entry["notes"]
    assert entry["first_date"] == OPEN.date and entry["last_date"] == CLOSE.date
    assert entry["occ_count"] == 1 and entry["open_count"] == 0
    assert json.loads(entry["detours"]) == ["重启无效"]
    assert json.loads(entry["solutions"])[0]["action"] == CLOSE.content
    detail = case(entry)
    assert detail["review"] == entry["status"] == "pending"
    assert detail["machine"] == OPEN.model and OPEN.sn in detail["case_no"]
    assert detail["description"] == ALARM and detail["parts"] == CLOSE.parts
    assert detail["solution"] == CLOSE.content and detail["status"] == "Close"
    assert detail["root_cause"] == CLOSE.cause and OPEN.content in detail["process"]
    assert detail["src_doc"] == project.name and "调机履历表" in detail["src_section"]
    assert "第3行" in detail["src_section"] and "第2行" in detail["src_section"]
    assert json.loads(detail["dates"]) == [OPEN.date, CLOSE.date]
    assert detail["reg_date"] == OPEN.date and detail["close_date"] == CLOSE.date
    assert ts_table.entry_detail(entry["id"]) == {} and ts_table.search() == []
    assert "controller module" not in ts_table.lookup_for_agent("80350092", None)
    assert sync(project)["skipped"] == 2 and touched == [CLOSE.date]
    assert queue() == [entry]
    assert ts_table.confirm_entries("admin", [entry["id"]])["confirmed"] == [entry["id"]]
    assert queue() == [] and case(entry)["review"] == "confirmed"
    assert "controller module" in ts_table.lookup_for_agent("80350092", None)
    assert "controller module" in ts_table.lookup_for_agent("G20 laser 1700", None)
    assert sync(project)["skipped"] == 2 and queue() == []


def test_explicit_fault_cross_day_and_multiple_devices(project):
    write(project, OPEN, replace(OPEN, sn="TEST-02"), replace(OPEN, fault="真空不足"),
          replace(CLOSE, fault="80350092 反复报警"), replace(CLOSE, fault="真空不足"),
          replace(CLOSE, sn="TEST-02", fault="G20 laser 1700"))
    assert sync(project)["queued"] == 3
    assert len(queue()) == 3
    for e in queue():
        detail = case(e)
        assert json.loads(detail["dates"]) == [OPEN.date, CLOSE.date]
        assert detail["process"].count(OPEN.content) == 1
    assert {case(e)["case_no"].split()[-1] for e in queue()} == {"TEST-01", "TEST-02"}


@pytest.mark.parametrize("changes", [
    {"sn": "TEST-02"}, {"model": "S207D"}, {"date": "2026-01-09"},
    {"date": "2026-01-01"}, {"date": "日期待定"}, {"sn": ""}, {"sn": "-"},
])
def test_do_not_infer_unrelated_closure(project, changes):
    first = replace(OPEN, sn=changes["sn"]) if changes.get("sn") in ("", "-") else OPEN
    write(project, first, replace(CLOSE, fault="", **changes))
    sync(project)
    assert queue() == []


def test_ambiguous_open_issues_not_linked(project):
    write(project, OPEN, replace(OPEN, fault="真空不足"), replace(CLOSE, fault=""))
    sync(project)
    assert queue() == []


@pytest.mark.parametrize("fault,content,expected", [
    ("F3 11111111 / G20 laser 1700", CLOSE.content, "11111111；1700"),
    ("", "F3 11111111 更换模块恢复", "11111111"),
    ("", "STG-29-80 调整恢复", "STG-29-80"),
    ("", "G20 laser 2710 报错更换模块恢复", "2710"),
])
def test_distinct_codes_never_inherit_unrelated_attempts(project, fault, content, expected):
    write(project, OPEN, replace(CLOSE, fault=fault, content=content))
    sync(project)
    [entry] = queue()
    assert entry["error_code"] == expected and entry["match_key"] == ts_table.match_key(expected)
    assert json.loads(case(entry)["dates"]) == [CLOSE.date] and entry["detours"] == "[]"


def test_shared_row_in_pool_and_row_movement(project):
    root = project.parents[1]
    write(root / "_同事调试履历原件池" / "副本.xlsx", OPEN)
    followup = replace(CLOSE, fault="")
    write(project, OPEN, followup)
    sync(project)
    [entry] = queue()
    assert case(entry)["description"] == ALARM
    write(project, replace(OPEN, fault="", content="培训"), OPEN, followup)
    sync(project)
    [moved] = queue()
    assert entry["id"] == moved["id"]
    assert "第4行" in moved["notes"] and "第4行" in case(moved)["src_section"]


def test_revised_row_replaces_only_automatic_pending_and_can_reopen(project):
    write(project, CLOSE, CLOSE)
    assert sync(project)["skipped"] == 1
    [draft] = queue()
    changed = replace(CLOSE, content="更换测试模块后恢复")
    write(project, changed)
    report = sync(project)
    assert report["withdrawn"] == report["queued"] == 1
    [new] = queue()
    assert case(new)["solution"] == changed.content and new["id"] != draft["id"]
    assert ts_table.confirm_entries("admin", [draft["id"]])["missing"] == [draft["id"]]
    write(project, replace(changed, resolved="未解决"))
    assert sync(project)["withdrawn"] == 1 and not queue()
    write(project, CLOSE)
    assert sync(project)["queued"] == 1
    write(project)
    assert sync(project)["withdrawn"] == 1 and not queue()


@pytest.mark.parametrize("status", ["confirmed", "rejected", "pending"])
def test_preserve_review_and_manual_edits_on_revision(project, status):
    write(project, CLOSE)
    sync(project)
    [first] = queue()
    eid = first["id"]
    ts_table.save_entry("admin", eid, status=status, title="人工核对")
    before = ts_table.entry_detail(eid, admin=True)
    write(project, replace(CLOSE, cause="接插件损坏"))
    assert sync(project)["queued"] == 1
    assert ts_table.entry_detail(eid, admin=True) == before
    assert len([e for e in queue() if e["id"] != eid]) == 1
    write(project, CLOSE)
    sync(project)
    assert ts_table.entry_detail(eid, admin=True) == before
    assert all(e["id"] == eid for e in queue())


def test_copy_pool_dedup_and_customer_scoping(project, monkeypatch):
    root = project.parents[1]
    pool = root / "_同事调试履历原件池"
    write(project, CLOSE)
    write(pool / "副本.XLSX", replace(CLOSE, owner="B"))
    write(root / "受限示例" / project.name, CLOSE)
    monkeypatch.setattr(acl_classify, "CUSTOMER_DICT", [(("受限示例",), "customer:test")])
    monkeypatch.setenv("SECURITY_ENABLED", "true")
    stats = sync(project)
    assert stats["skipped"] == 1 and stats["queued"] == 2
    assert {e["customers"] for e in queue()} == {"", "test"}
    secret = next(e for e in queue() if e["customers"])
    assert case(secret)["customer"] == "test" and case(secret)["handler"] == ""
    ts_table.confirm_entries("admin", [secret["id"]])
    scopes = {"cat:fault_history", "model:S307E"}
    user = acl.User(uid="eng", role="engineer", clearance=4, active_scopes=frozenset(scopes))
    assert not ts_table.search(user)
    assert "controller module" not in ts_table.lookup_for_agent("80350092", user)
    assert ts_table.search(replace(user, active_scopes=frozenset(scopes | {"cust:test"})))[0]["id"] == secret["id"]


def test_isolated_from_confirmed_same_code_and_remerge(project):
    write(project, CLOSE)
    with closing(ts_table._conn()) as c:
        existing, _ = ts_table.add_case(c, "S307E", dict(unit="Laser", error_code="80350092",
                                        description="旧现场记录"), "合成资料", "1", "none", "confirmed")
        c.execute("UPDATE ts_entries SET status='confirmed',occ_count=2 WHERE id=?", (existing,))
        c.execute("""INSERT INTO ts_entries(entry_key,machine,unit,error_code,title,origin,status,match_key)
                     VALUES ('oem|demo','S307E','Laser','80350092','原厂示例','oem','confirmed','80350092')""")
        oem = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.commit()
    old = ts_table.entry_detail(existing)
    sync(project)
    [draft] = queue()
    assert ts_table.entry_detail(existing) == old
    assert all(e["id"] != draft["id"] for e in ts_table.related(oem))
    assert ts_table.remerge(log=lambda *_: None) == 0
    with closing(ts_table._conn()) as c:
        ts_table.consolidate(c, draft["id"])
    assert queue() == [draft]
    assert "controller module" not in ts_table.lookup_for_agent("80350092", None)
    ts_table.confirm_entries("admin", [draft["id"]])
    assert "controller module" in ts_table.lookup_for_agent("80350092", None)


def test_bad_file_rolls_back_and_continues_then_retries(project):
    write(project, CLOSE)
    with ZipFile(project, "a") as book:
        # 追加损坏的共享字符串表，使这份文件整体暂缓。
        book.writestr("xl/sharedStrings.xml", "<sst>")
    write(project.parent / "正常.xlsx", replace(CLOSE, sn="TEST-02"))
    report = worklog_sync.sync_worklogs([project.parent])
    assert len(report["errors"]) == len(queue()) == 1
    write(project, CLOSE)
    assert sync(project)["queued"] == 1 and len(queue()) == 2


def test_abort_after_stream_read_does_not_mark_partial_success(project, monkeypatch):
    write(project, CLOSE)
    read = worklog_sync.iter_rows

    def unstable(*args, **kwargs):
        yield from read(*args, **kwargs)
        raise OSError("读取后被替换")

    with monkeypatch.context() as mp:
        mp.setattr(worklog_sync, "iter_rows", unstable)
        assert worklog_sync.sync_worklogs([project.parent])["errors"]
    with closing(ts_table._conn()) as c:
        assert not c.execute("SELECT * FROM ts_worklog_rows").fetchall()
    assert not queue() and sync(project)["queued"] == 1


def test_queue_and_row_cache_rollback_together(project, monkeypatch):
    write(project, CLOSE)

    def fail(*args, **kwargs):
        raise RuntimeError("模拟写入案例失败")

    with monkeypatch.context() as mp:
        mp.setattr(ts_table, "insert_case", fail)
        assert worklog_sync.sync_worklogs([project.parent])["errors"]
    with closing(ts_table._conn()) as c:
        for table in ("ts_entries", "ts_cases", "ts_worklog_rows"):
            assert c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert sync(project)["queued"] == 1


def test_cli_scan_dry_run_and_manifest_compatibility(project, tmp_path):
    root = project.parents[1]
    write(project, CLOSE)
    write(root / "_历史版本" / "旧版.xlsx", replace(CLOSE, sn="TEST-02"))
    encrypted = root / "加密.xlsx"
    encrypted.write_bytes(bytes.fromhex("e0a891e7d8f205ac0002000000100000") + b"data")
    pool = tmp_path / "其他目录"
    write(pool / "合成.xlsx", replace(CLOSE, sn="TEST-03"))
    env = dict(os.environ, HOME=str(tmp_path), WORKLOG_XLSX_ROOTS=os.pathsep.join([str(root), str(pool)]))
    script = Path(__file__).resolve().parents[1] / "scripts" / "ingest_local.py"

    def run(*args):
        return subprocess.run([sys.executable, str(script), *args], check=True, capture_output=True,
                              text=True, env=env).stdout

    assert "关闭候选 2" in run("--worklog", "--dry-run")
    assert not Path(ts_table.DB).exists()
    assert "新增待确认 1" in run("--worklog", "--source", str(root))
    assert len(queue()) == 1
    assert "新增待确认 1" in run("--worklog", "--source", str(root), "--source", str(pool))
    assert "重复或未变 2" in run("--worklog")
    env.pop("WORKLOG_XLSX_ROOTS")
    assert "重复或未变 1" in run("--worklog")
    manifest = tmp_path / "manifest.json"
    manifest.write_text("[]")
    assert "清单 0 份" in run(str(manifest), "--dry-run")

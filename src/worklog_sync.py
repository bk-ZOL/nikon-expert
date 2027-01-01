"""本地履历增量同步。行缓存、案例和 #14 待确认条目共用 TS 连接和事务。"""
import hashlib
import json
import re
import zlib
from collections import Counter
from contextlib import ExitStack
from dataclasses import asdict
from itertools import groupby
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from scripts import local_scan
from src import acl_classify, machine_model, ts_table
from src.worklog_extract import Finding, Record, classify, incidents
from src.worklog_xlsx import iter_rows


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _hash(*values):
    return hashlib.sha256(_json(values).encode()).hexdigest()


def _init_cache(c):
    # 没有故障的行只记指纹和位置。副本允许共享提炼结果，保留各自的文件归属。
    c.executescript("""
        CREATE TABLE IF NOT EXISTS ts_worklog_rows (
            source TEXT, fingerprint TEXT, doc TEXT, sheet TEXT, row_no INTEGER, day TEXT,
            customer TEXT, device TEXT, evidence TEXT, PRIMARY KEY (source, fingerprint));
        CREATE INDEX IF NOT EXISTS ix_worklog_fingerprint ON ts_worklog_rows(fingerprint);
        CREATE INDEX IF NOT EXISTS ix_worklog_device ON ts_worklog_rows(device, day);
    """)


def _identity(row, source, customer):
    model, sn = row.model.upper().strip(), row.sn.upper().strip()
    # 缺少机台身份时只认本文件内的重复，不用默认机型或相邻行猜 SN。
    identified = all(not re.fullmatch(r"[-—/0.\s]*|无|未知|不详|待定|未填|N/?A|NONE|NULL|TBD", x)
                     for x in (model, sn))
    fingerprint = _hash(customer, model, sn, row.date, row.stage, row.task, row.content, row.fault,
                        row.resolved, row.cause, row.parts, row.status, row.remarks, "" if identified else source)
    device = _hash(customer, model, sn) if identified else fingerprint
    return fingerprint, device


def _records(c, device):
    # 项目目录和原件池有同一行时，只算一次。按日期排序也兼容倒序填写的履历。
    rows = c.execute("""SELECT * FROM ts_worklog_rows WHERE device=?
                        ORDER BY day, row_no, rowid""", (device,))
    for day, same_day in groupby(rows, key=lambda r: r["day"]):
        unique = {}
        for r in same_day:
            fp = r["fingerprint"]
            if fp not in unique:
                unique[fp] = Record(r["doc"], r["sheet"], r["row_no"], fp, day,
                                    Finding(**json.loads(r["evidence"])), set())
            unique[fp].locations.add((r["source"], r["sheet"]))
        yield from unique.values()


def _unit(text):
    if re.search(r"laser|激光", text, re.I):
        return "Laser"
    for name in ts_table.UNITS:
        if re.search(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", text, re.I):
            return name
    return "其他"


def _notes(group, section):
    link = "末行未复述故障，按同表唯一未结项关联，需核对。 " if not group[-1].finding.fault else ""
    return f"本地履历标记已解决、原因明确且已关闭。{link}来源 {section}"


def _enqueue(c, key, group, customer, section):
    first, last = group[0], group[-1]
    final = last.finding
    families = machine_model.models_in_query(final.model)
    machine = families[0] if len(families) == 1 else final.model or "未知"
    title = first.finding.fault
    codes = list(dict.fromkeys(code for record in group for code in record.finding.codes))
    code = "；".join(codes)
    unit = _unit(title + " " + final.process)
    days = list(dict.fromkeys(record.day for record in group if record.day))
    exp = ts_table.exp_type_of(last.doc)
    counts = {"field": int(exp == ts_table.EXP_FIELD), "refurb": int(exp == ts_table.EXP_REFURB), "count": 1}
    causes = [{"cause": final.cause, **counts}]
    solutions = [{"action": final.solution, "for_cause": final.cause, **counts}]
    detours = list(dict.fromkeys(step for record in group for step in record.finding.failed))
    # 不调用 add_case 的通用同码归并和 LLM 重整。案例和摘要一次提交，均由原队列审核。
    eid = c.execute("""INSERT INTO ts_entries(
        entry_key, machine, unit, error_code, title, root_causes, solutions, detours, parts,
        occ_count, occ_dates, first_date, last_date, customers, status, origin, match_key,
        exp_mix, updated_at, notes)
        VALUES (?,?,?,?,?,?,?,?,?,1,?,?,?,?,'pending','field',?,?,?,?)""",
        (key, machine, unit, code, title, _json(causes), _json(solutions), _json(detours),
         _json([final.parts] if final.parts else []), _json(days[:1]), first.day, last.day,
         "" if customer == "none" else customer, ts_table.match_key(code), exp + "1", ts_table._now(),
         _notes(group, section))).lastrowid
    process = "\n".join(f"{r.day} [{r.finding.status}] {r.finding.process}" for r in group)
    case = dict(case_no=f"{final.model} SN {final.sn or '未知'}", reg_date=first.day, close_date=last.day,
                unit=unit, error_code=code, description=title, process=process, solution=final.solution,
                root_cause=final.cause, parts=final.parts, status="Close")
    ts_table.insert_case(c, eid, final.model, case, last.doc, section, customer, key, dates=days)


def _reconcile(c, device, stats):
    """只对变动机台的缓存证据做关联。已审、驳回和手工改过的版本不覆盖。"""
    prefix = ts_table.WORKLOG_PREFIX + device + "|"
    existing = {r["entry_key"]: r for r in c.execute(
        "SELECT id,entry_key,status,edited,notes FROM ts_entries WHERE entry_key GLOB ?", (prefix + "*",))}
    customer = c.execute("SELECT customer FROM ts_worklog_rows WHERE device=? LIMIT 1", (device,)).fetchone()
    for group in incidents(_records(c, device)):
        key = prefix + _hash(*(r.fingerprint for r in group))
        previous = existing.pop(key, None)
        section = " → ".join(f"{r.doc} / {r.sheet} 第{r.row}行" for r in group)
        if previous:
            notes = _notes(group, section)
            if previous["status"] == "pending" and not previous["edited"] and previous["notes"] != notes:
                c.execute("UPDATE ts_entries SET notes=? WHERE id=?", (notes, previous["id"]))
                c.execute("UPDATE ts_cases SET src_section=?,src_doc=? WHERE entry_id=?",
                          (section, group[-1].doc, previous["id"]))
            continue
        _enqueue(c, key, group, customer[0], section)
        stats["queued"] += 1
    for row in existing.values():
        if row["status"] == "pending" and not row["edited"]:
            # 履历被修正（包括从 Close 改回 Open）后撤下旧的自动草稿，避免误确认。
            c.execute("DELETE FROM ts_cases WHERE entry_id=?", (row["id"],))
            c.execute("DELETE FROM ts_entries WHERE id=?", (row["id"],))
            stats["withdrawn"] += 1


def _sync_file(c, root, item):
    path = root / item["rel"]
    source = _hash(str(path.absolute()))
    customer = acl_classify.customer_of(acl_classify._match_customer(str(path).casefold()))
    stats = Counter(files=1)
    matched, seen, changed = set(), set(), set()
    if c is not None:
        c.execute("BEGIN IMMEDIATE")
        old = {r["fingerprint"]: r for r in c.execute(
            "SELECT fingerprint,device,sheet,row_no FROM ts_worklog_rows WHERE source=?", (source,))}
    with local_scan.open_source(root, item) as stream:
        for row in iter_rows(stream, matched_sheets=matched):
            stats["rows"] += 1
            fp, device = _identity(row, source, customer)
            if fp in seen:
                stats["skipped"] += 1
                continue
            seen.add(fp)
            previous = old.pop(fp, None) if c is not None else None
            if previous:
                if (previous["sheet"], previous["row_no"]) != (row.sheet, row.row):
                    c.execute("UPDATE ts_worklog_rows SET sheet=?,row_no=? WHERE source=? AND fingerprint=?",
                              (row.sheet, row.row, source, fp))
                    changed.add(previous["device"])
                stats["skipped"] += 1
                continue
            copy = c.execute("SELECT evidence FROM ts_worklog_rows WHERE fingerprint=? LIMIT 1",
                             (fp,)).fetchone() if c is not None else None
            if copy:
                evidence = copy["evidence"]
                stats["skipped"] += 1
            else:
                finding = classify(row)
                evidence = _json(asdict(finding)) if finding else ""
                stats["filtered" if not finding else finding.status] += 1
            if c is not None:
                if evidence:
                    changed.add(device)
                c.execute("""INSERT INTO ts_worklog_rows
                             (source,fingerprint,doc,sheet,row_no,day,customer,device,evidence)
                             VALUES (?,?,?,?,?,?,?,?,?)""",
                          (source, fp, path.name, row.sheet, row.row, row.date, customer,
                           device if evidence else "", evidence))
    stats["sheets"] = len(matched)
    if c is not None and matched:
        for fp, prior in old.items():
            changed.add(prior["device"])
            c.execute("DELETE FROM ts_worklog_rows WHERE source=? AND fingerprint=?", (source, fp))
        for device in sorted(changed - {""}):
            _reconcile(c, device, stats)
    return stats


def sync_worklogs(roots, *, dry_run=False, limit=0):
    """按工作簿原子提交。预检只统计源行，不打开数据库。文件损坏、正在写入时留待重试。"""
    stats, errors = Counter(), []
    with ExitStack() as stack:
        c = None
        if not dry_run:
            Path(ts_table.DB).parent.mkdir(parents=True, exist_ok=True)
            c = ts_table._conn()
            stack.callback(c.close)
            _init_cache(c)
        for root in roots:
            root = Path(root).expanduser().absolute()
            try:
                for item in local_scan.iter_xlsx(root, errors):
                    if limit and stats["files"] >= limit:
                        break
                    try:
                        report = _sync_file(c, root, item)
                        if c is not None:
                            c.commit()
                        stats.update(report)
                    except (OSError, BadZipFile, ParseError, KeyError, IndexError, ValueError,
                            zlib.error, EOFError, RuntimeError) as exc:
                        if c is not None:
                            c.rollback()
                        errors.append(f"{item['rel']}：{type(exc).__name__}")
            except OSError as exc:
                errors.append(f"{root.name}：{type(exc).__name__}")
    return {**stats, "errors": errors}

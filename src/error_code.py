"""现场错误码写法 → 手册 / 原文换算。

现场（工作日志、故障履历）写 STG-29-80：控制器 STG、主码 29H、细分码 80H（都是十六进制）。
机台报警界面写「STG - FATAL - E Detail: 60730410 FFF0FE17 00000000 00000000」：第 1、2 串各取最后两位 = STG-10-17。对应：
  - STG 错误信息原文 e_st_0540（WPS「5.Error code」目录）：#29H 节下的「80H: …」行；
  - 《Error Code List》STG-xxxx-x (0B20xxxx) 章 (2) Unit Error Code List：主码「|29|」行、细分码「FFFF**80」行。
8 位单元码：用原文标题中的单元和后四位解析 WLSP-F4-21、F3-47 等简写。重码时列出候选。

环境变量：
  ERROR_TEXT_DIR    错误信息原文所在目录（默认 data/kwiki_mirror/5.Error code）
  ERROR_CODE_LISTS  手册文档名关键字，按优先顺序，逗号分隔（默认先 S207D/S307E 再 S206D 系）
"""
import os
import re
from contextlib import closing
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path

from src import acl, machine_model as mm

FIELD_RE = re.compile(r"(?<![A-Z0-9])(STG)[\s\-_]?([0-9A-F]{2})H?(?:[\s\-_/]([0-9A-F]{2})H?)?(?![0-9A-Z])", re.I)
TEXT_PREFIX = {"STG": "e_st_"}
_PLATFORM = {"S207D": "X4", "S307E": "X4", "S308F": "X6"}

# 与 ingest_error_text 的标题对应。ALG 和 AL 属于不同单元。
_UNITS = {"WL", "RL", "MAC", "BSA", "CHMBR", "AL", "ALG", "LC", "OPD"}
_ALIASES = {"WLSP": "WL", "RLSP": "RL"}
_UNIT_CODE = re.compile(
    r"(?:([A-Z]+)(?:\s*-\s*|\s+))?#?([0-9A-F]{8}|[0-9A-F]{2}-?[0-9A-F]{2})H?"
)
_UNIT_TITLE = re.compile(r"^([A-Z]+)\s+#([0-9A-F]{8})H(?:\s|$)", re.I)


def parse_unit_code(text: str):
    """解析单个现场简写 / 完整码，返回 (单元或空串, 四位或八位十六进制码)。"""
    match = _UNIT_CODE.fullmatch((text or "").strip().upper())
    if not match:
        return None
    unit, digits = match.groups()
    unit = _ALIASES.get(unit, unit or "")
    if unit and unit not in _UNITS:
        return None
    return unit, digits.replace("-", "")


def result_labels(row: dict) -> str:
    """错误码命中的机型/平台、页码。FTS 没有页码列，按章节标题和手册页脚补显。"""
    models = mm.display_model(row.get("machine_model"), row.get("doc_name", ""))
    labels = [f"[{model}/{row.get('platform') or _PLATFORM.get(model, '未标注')}]"
              for model in models.split(",")]
    page = row.get("page_start") or row.get("page")
    chapter = row.get("chapter", "")
    if not page:
        section = row.get("section_title") or ""
        title = re.search(r"第\s*(\d+(?:-\d+)*)\s*页|\bPage\s+(\d+)", section, re.I)
        if title:
            page = title.group(1) or title.group(2)
        else:
            # 只认明确的印刷页码，原文的 #29H、行号等不能当页码。
            footer = re.search(r"■\s*(?:([A-Z]+)\s*-\s*)?(\d+(?:-\d+)*)\s*■|\bP\.\s*(\d+(?:-\d+)*(?:/\d+)?)",
                               section + "\n" + (row.get("text") or ""), re.I)
            if footer:
                chapter, numbered, printed = footer.groups()
                page = numbered or printed
    prefix = f"{chapter} 章" if chapter else ""
    labels.append(f"[{prefix}第 {page} 页]" if page else "[页码未标注]")
    return " ".join(labels)


# 机台报警界面的写法（2026-10-15 用户说明）：
#   STG - FATAL - E Detail:
#   60730410 FFF0FE17 00000000 00000000
# 第一段是 Unit（STG）；第 1、2 串 8 位码各取最后两位 → 主码 10、细分码 17 → STG-10-17。
# 目前只确认了 STG 的规则；其他 Unit 的报警界面写法还没找到统一标准，不换算（免得猜错带偏检索）。
SCREEN_RE = re.compile(
    r"(?<![A-Z0-9])(STG)\s*-\s*(?:FATAL|WARNING|WARN|ERROR|ALARM|INFO)?[^0-9A-Z]{0,6}[A-Z]?\s*"
    r"(?:DETAIL\s*:?)?\s*([0-9A-F]{8})\s+([0-9A-F]{8})", re.I | re.S)


def from_screen(text: str) -> list:
    """报警界面原文 → ["STG-10-17", …]。"""
    out = []
    for unit, s1, s2 in SCREEN_RE.findall(text or ""):
        code = f"{unit.upper()}-{s1[-2:].upper()}-{s2[-2:].upper()}"
        if code not in out:
            out.append(code)
    return out


def lookup_args(text: str, want_models=None) -> tuple:
    """先保留原问题中的机型，再将报警界面原文换算成可精确匹配的代码。"""
    raw = (text or "").strip()
    want_str = want_models if isinstance(want_models, str) else ",".join(want_models or [])
    if not raw:
        return "", ",".join(mm.normalize(want_str))
    code, want = mm.split_model_query(raw, want_str)
    return (from_screen(code) or [code])[0], ",".join(want)


def annotate(text: str) -> str:
    """问题里贴了报警界面原文时，在后面注明换算出的错误码，方便检索和模型理解。"""
    codes = from_screen(text)
    return f"{text}（报警界面换算：{'、'.join(codes)}）" if codes else text


def parse(text: str) -> list:
    """从文字里找现场写法的错误码，返回 [(控制器, 主码, 细分码或空), …]（大写、去重、保持顺序）。
    报警界面原文（STG - FATAL - E Detail: 60730410 FFF0FE17 …）先换算成 STG-10-17 再找。"""
    out = []
    text = " ".join(from_screen(text)) + " " + (text or "")
    for c, m, d in FIELD_RE.findall(text.upper()):
        k = (c, m, d or "")
        if k not in out:
            out.append(k)
    return out


def _clean(s: str) -> str:
    return " ".join(s.replace("<br>", " ").split())


# ── 原文文件（e_st_0540）──────────────────────────────────────────
def _text_file(ctrl: str):
    d = Path(os.getenv("ERROR_TEXT_DIR", "data/kwiki_mirror/5.Error code"))
    files = sorted(d.glob(TEXT_PREFIX.get(ctrl, "-") + "*")) if d.exists() else []
    return files[-1] if files else None


def from_text_file(ctrl: str, main: str, det: str = ""):
    """返回 {"file", "line", "title", "detail"}；找不到返回 None。"""
    f = _text_file(ctrl)
    if not f:
        return None
    lines = f.read_bytes().decode("euc_jp", errors="ignore").splitlines()
    start = next((i for i, l in enumerate(lines) if l.strip().upper() == f"#{main}H"), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"#[0-9A-F]{2}H\s*$", lines[i].strip())),
               len(lines))
    body = [l.rstrip() for l in lines[start + 1:end]]
    title = next((l.strip() for l in body if l.strip()), "")
    out = {"file": f.name, "line": start + 1, "title": title, "detail": ""}
    if det:
        for i, l in enumerate(body):
            m = re.match(rf"\s*{det}H\s*:\s*(.*)", l, re.I)
            if m:
                text, ind = [m.group(1).strip()], len(l) - len(l.lstrip())
                for nxt in body[i + 1:]:                     # 缩进更深的续行
                    if not nxt.strip() or re.match(r"\s*[0-9A-F]{2}H\s*:", nxt) or \
                            len(nxt) - len(nxt.lstrip()) <= ind:
                        break
                    text.append(nxt.strip())
                out["detail"] = " ".join(text)
                break
    return out


# ── 手册《Error Code List》──────────────────────────────────────
_manual_cache = {}


def _manual_chapter(ctrl: str, want_models=None, user=None):
    """在可见且匹配的单本手册中拼接 Unit Error Code List，保留机型和章内页码。"""
    db = Path(os.getenv("FTS_DB_PATH", "./data/fts.db")).resolve()
    if not db.is_file():
        return None, "", []
    keywords = os.getenv("ERROR_CODE_LISTS", "S207D S307E Error Code List,S206D S305B S306C S306D Error Code List")
    # 有权限限制时每次走 doc_acl，避免跨账号或撤权后复用旧内容。
    clause, params = acl.fts_acl_clause(user)
    key = (db, db.stat().st_mtime_ns, keywords, ctrl, tuple(want_models or ()))
    cached = _manual_cache.get(key) if not acl.security_enabled() else None
    if cached is not None:
        return cached
    try:
        import pysqlite3 as sq
    except Exception:
        import sqlite3 as sq
    sql = ("SELECT doc_name, machine_model, section_title, text FROM doc_fts "
           "WHERE doc_name LIKE ? AND doc_name LIKE '%Error Code List%'"
           + clause + " ORDER BY doc_name, rowid")
    marker = re.compile(rf"■\s*{ctrl}\s*-\s*(\d+)\s*■")
    with closing(sq.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
        for kw in keywords.split(","):
            records = con.execute(sql, [f"%{kw.strip()}%", *params])
            for name, group in groupby(records, key=lambda r: r[0]):
                rows = list(group)
                # 旧库将 S207D/S307E 合并为 S207D，双机型手册还需识别标题中的适用机型。
                named = mm.infer_model(name=name, default="")
                models = ",".join(dict.fromkeys(mm.normalize(rows[0][1]) + mm.normalize(named)))
                if not mm.matches_query_models(models, want_models):
                    continue
                pages = {i: m.group(1) for i, r in enumerate(rows) if (m := marker.search(r[3] or ""))}
                if not pages:
                    continue
                chapter = range(max(min(pages) - 1, 0), max(pages) + 1)
                chunks = [(rows[i][3], pages.get(i, "")) for i in chapter
                          if "Unit Error Code List" in (rows[i][2] or "")]
                if chunks:
                    res = (name, models, chunks)
                    if not acl.security_enabled():
                        _manual_cache.clear()
                        _manual_cache[key] = res
                    return res
    return None, "", []


def from_manual(ctrl: str, main: str, det: str = "", want_models=None, user=None):
    """返回手册来源、机型、章内页码及对应条目；找不到返回 None。"""
    name, models, chunks = _manual_chapter(ctrl, want_models, user=user)
    if not chunks:
        return None
    lines, pages = [], []
    for text, pg in chunks:
        for l in text.splitlines():
            lines.append(l)
            pages.append(pg)
    start = next((i for i, l in enumerate(lines) if re.match(rf"\|\s*{main}\s*\|", l.strip(), re.I)), None)
    if start is None:
        return None
    cells = lines[start].strip().strip("|").split("|")
    out = {"doc": name, "machine_model": models, "chapter": ctrl, "page": pages[start],
           "title": _clean(cells[1]) if len(cells) > 1 else "", "detail": ""}
    if det:
        for i in range(start + 1, len(lines)):
            l = lines[i].strip()
            if re.match(r"\|\s*[0-9A-F]{2}\s*\|", l):            # 到了下一个主码
                break
            m = re.match(rf"\|\|\s*[^|]*?{det}\s*\|([^|]*)\|", l, re.I)   # FFFF**80、FFFFNN70 都以细分码结尾
            if m:
                out["detail"] = _clean(m.group(1))
                out["page"] = pages[i] or out["page"]
                break
    return out


def _normalize_models(want_models, fallback_text: str = "") -> list:
    if want_models is None:
        return mm.models_in_query(fallback_text)
    raw = want_models if isinstance(want_models, str) else ",".join(want_models)
    return mm.normalize(raw)


def _lookup_stg(code_text: str, user=None, want_models=None) -> str:
    """把现场写法换算成手册 / 原文里的条目；文字里没有现场写法时返回空串。"""
    if not acl.can_see(user, "oem_manual"):
        return ""
    want = _normalize_models(want_models, code_text)
    # 现场原文只有 207 版本，不能把它作为其他机型的对策。
    use_text = mm.matches_query_models("S207D", want) and acl.can_see(user, "oem_manual", "S207D")
    parts = []
    for ctrl, main, det in parse(code_text):
        name = f"{ctrl}-{main}" + (f"-{det}" if det else "")
        lines = [f"【{name}】= {ctrl} 控制器，主码 #{main}H" + (f"，细分码 {det}H" if det else "")]
        t = from_text_file(ctrl, main, det) if use_text else None
        if t:
            labels = result_labels({"machine_model": "S207D"})
            lines.append(f"  · {labels} 原文 {t['file']}（第 {t['line']} 行 #{main}H）：{t['title']}")
            if det:
                lines.append(f"      {det}H：{t['detail'] or '（这一节里没有这个细分码）'}")
        m = from_manual(ctrl, main, det, want, user=user)
        if m:
            lines.append(f"  · {result_labels(m)} 手册《{m['doc']}》Unit Error Code List 主码 {main}：{m['title'][:300]}")
            if det:
                lines.append(f"      细分码 {det}：{m['detail'] or '（表里没有这个细分码）'}")
        if not t and not m:
            lines.append("  · 原文和手册里都没找到这个主码。")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


@dataclass(frozen=True)
class _Resolution:
    query: str             # 空串表示需要用户消歧，不能继续搜原简码
    note: str = ""
    unit: str = ""
    originals: list = field(default_factory=list)
    want_models: tuple = ()


def _resolve(code: str, user=None, want_models=None) -> _Resolution:
    from src import fulltext

    raw = (code or "").strip()
    if not raw:
        return _Resolution("")
    want_str = "" if want_models is None else (
        want_models if isinstance(want_models, str) else ",".join(want_models)
    )
    clean_code, want = mm.split_model_query(raw, want_str)
    parsed = parse_unit_code(clean_code)
    if not parsed:
        try:
            note = _lookup_stg(clean_code, user=user, want_models=want)
        except (OSError, fulltext.sqlite3.Error) as exc:
            note = f"STG 原文换算失败，已按原码检索（{exc}）。"
        return _Resolution(clean_code, note, want_models=tuple(want))

    unit, digits = parsed
    # 只认 ingest_error_text 写入的标题。先过滤权限、机型，再按 (单元, 完整码)
    # 合并多语言和多版本；这里不能 LIMIT，否则会把重码误判为唯一命中。
    candidates = {}
    for row in fulltext.search_error_titles(digits, user=user, machine_model=",".join(want) or None):
        match = _UNIT_TITLE.match(row["section_title"])
        if not match or not mm.matches_query_models(row["machine_model"], want):
            continue
        ctrl, full = (s.upper() for s in match.groups())
        if ctrl in _UNITS and (not unit or ctrl == unit) and full.endswith(digits):
            candidates.setdefault((ctrl, full), []).append(row)

    if len(candidates) > 1:
        options = "\n".join(f"- {ctrl}-{full}" for ctrl, full in sorted(candidates))
        return _Resolution("", f"【{clean_code}】有多个候选，请指定单元和完整 8 位码后再查。\n{options}",
                           want_models=tuple(want))
    if not candidates:
        # 有的完整码只在手册大表格中出现，仍按原写法精确检索。
        note = f"【{clean_code}】未找到对应的 8 位码标题，仅查原写法。" if len(digits) == 4 else ""
        return _Resolution(clean_code, note, want_models=tuple(want))
    ((ctrl, full), originals), = candidates.items()
    return _Resolution(full, f"【{clean_code}】对应 {ctrl} #{full}H", ctrl, originals, want_models=tuple(want))


def lookup(code_text: str, want_models=None) -> str:
    """返回 STG 换算、单元码对应关系或消歧提示。"""
    return _resolve(code_text, want_models=want_models).note


def _reference_focus(row: dict, unit: str, full: str) -> str:
    """手册可能同时列出 AL、ALG 等单元。优先定位带单元的原码，明确冲突时排除。"""
    text = f'{row["text"]}\n{row["section_title"]}'
    focus = full
    for match in re.finditer(rf"(?<![A-Z0-9])([A-Z]+)(?:\s*-\s*|\s+#?){full}H?(?![A-Z0-9])", text, re.I):
        prefix = match[1].upper()
        ctrl = _ALIASES.get(prefix, prefix)
        if ctrl == unit:
            return match[0]
        if ctrl in _UNITS:
            focus = ""
    return focus


def search_error_code(code: str, limit: int = 8, user=None, want_models=None) -> tuple[str, str, list]:
    """MCP 与智能体共用，返回 (换算说明, 开窗用的完整检索词, 命中记录)。"""
    from src.fulltext import search_fts_exact

    resolved = _resolve(code, user, want_models)
    query, unit, want = resolved.query, resolved.unit, list(resolved.want_models)
    if not query:
        return resolved.note, query, []

    # 直接用命中标题的原文，避免其他单元的正文引用挤掉目标原文。
    results = list(resolved.originals)
    if len(results) < limit:
        model_arg = ",".join(want) or None
        for row in search_fts_exact(query, limit=limit, user=user, machine_model=model_arg):
            if not mm.matches_query_models(row["machine_model"], want):
                continue
            if unit:
                if row["doc_type"] == "error_code":
                    continue
                row["focus"] = _reference_focus(row, unit, query)
                if not row["focus"]:
                    continue
            results.append(row)
    return resolved.note, query, results[:limit]

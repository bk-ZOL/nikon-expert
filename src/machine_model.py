"""机型推断及检索标签。存储为逗号分隔的机型名，COMMON 表示通用目录。

明确指定机型时按完整标签匹配。没指定时按 PRIMARY_MODELS 的顺序加权。
"""
import os
import re
from functools import lru_cache

# 同族别名。S207D / S307E 共用部分手册，但各自的机台号、参数不能混用。
_ALIASES = {
    "S206D": ("S205C", "S205D", "S206C", "S206D", "S305B", "S305C", "S305D", "S306B", "S306C", "S306D"),
    "S207D": ("S207D", "SEB10", "SEB11", "SEB12"),
    "S307E": ("S307E", "SEI1", "SEI2", "SEI3"),
    "S208": ("S208",),
    "SF100": ("SF100", "SF110", "SF120", "SF130", "SF140", "SF200"),
    "S308F": ("S308F", "AR-X6", "EX-X6", "ARX6", "EXX6", "X6"),
}
DIR_FAMILY = {"206": "S206D", "207": "S207D", "307": "S307E", "208": "S208",
              "SF100": "SF100", "308": "S308F"}
ORDER = ["COMMON", "S207D", "S307E", "S206D", "S208", "SF100", "S308F"]


def tag_aliases(model: str) -> list:
    """向量库旧标记可能仍是同族别名；NSR- 前缀不影响子串预选。"""
    return list(_ALIASES.get(model, (model,)))


# 保留中文相邻、下划线分隔及 S207DS307E 连写，排除 4S207D、SEI10 等部件号。
_PREFIX = r"(?<![A-Z0-9])(?:NSR[ -]?)?"
_SUFFIX = r"(?![A-Z0-9])"
_SHORT = {"S206D": r"20[56][CD]?|30[56][BCD]?", "S207D": "207D?", "S307E": "307E?",
          "S208": "208[A-Z]?", "S308F": "308F?"}


def _rules(loose=False):
    for tag, aliases in _ALIASES.items():
        body = "|".join(aliases)
        if tag == "S208":
            body = "S208[A-Z]?"
        if loose:
            # 纯数字简写不能吃掉 E-207、STG-... 等错误码中的数字。
            if tag in _SHORT:
                body += rf"|S(?:{_SHORT[tag]})|(?<![-.])(?:{_SHORT[tag]})"
            if tag == "SF100":
                body += r"|SF\s+(?:1[0-4]0|200)"
            if tag == "S207D":
                body = r"SEB10[~～-](?:SEB)?12|" + body
            if tag == "S307E":
                body = r"SEI1[~～-](?:SEI)?3|" + body
        yield tag, re.compile(rf"{_PREFIX}(?:{body}){_SUFFIX}", re.I)


STRICT = list(_rules())
LOOSE = list(_rules(loose=True))
CONTENT = STRICT
DOC_NO = re.compile(r"(?<![0-9A-Z])(S20[5678][A-Z]?|S30[5678][A-Z]|SF1[0-4]0|SF200)-[A-Z]{2,}-", re.I)
_JOINED = re.compile(r"(?<=S207D)(?=S307E)|(?<=S307E)(?=S207D)", re.I)


def _common_dirs():
    return [d.strip() for d in os.getenv("COMMON_DIRS", "光刻原理").split(",") if d.strip()]


def _sort_tags(tags):
    tags = [t for t in dict.fromkeys(tags) if t]
    return sorted(tags, key=lambda t: ORDER.index(t) if t in ORDER else len(ORDER))


def _default():
    return os.getenv("DEFAULT_MACHINE_MODEL", "S207D")


def _primary():
    return [m.strip() for m in os.getenv("PRIMARY_MODELS", "S207D,S206D").split(",") if m.strip()]


def _families(text, rules=STRICT):
    text = _JOINED.sub(" ", text or "")
    return [tag for tag, pat in rules if pat.search(text)]


def infer_model(rel_path: str = "", name: str = "", *, default=None) -> str:
    """通用目录保留具体机型证据；普通路径优先取最近的机型目录。"""
    parts = [p for p in re.split(r"[\\/]", rel_path or "") if p]
    found = _families(name or (parts[-1] if parts else ""))
    if any(d in (rel_path or "") for d in _common_dirs()):
        return ",".join(_sort_tags(["COMMON", *found]))
    for part in reversed(parts[:-1]):
        if part in DIR_FAMILY:
            return DIR_FAMILY[part]
    return ",".join(_sort_tags(found)) or (_default() if default is None else default)


def normalize(tags: str) -> list:
    """把多机型标签和旧写法 NSR-S207D 归一成机型列表，保留未知机型。"""
    out = []
    for raw in re.split(r"[,，;/\s]+", tags or ""):
        if raw:
            out.extend(_families(raw) or [raw.upper().removeprefix("NSR-")])
    return list(dict.fromkeys(out))


def models_in_query(query: str) -> list:
    return _families(query, LOOSE)


def split_model_query(query: str, machine_model: str = "") -> tuple:
    """显式过滤优先。机型已经约束元数据，无需在每段正文中重复出现。"""
    want = normalize(machine_model) or models_in_query(query)
    if not want:
        return query, []
    text = _JOINED.sub(" ", query)
    for _, pat in LOOSE:
        text = pat.sub(" ", text)
    text = " ".join(text.split()).strip(" ,，、/：:")
    # 只查机型时仍可在 FTS 的 machine_model 列中检索。
    return (text if text.strip('" ') else want[0]), want


def display_model(tags: str, name: str = "") -> str:
    """展示优先具体机型。缺标时只采用文件名证据，绝不补默认机型。"""
    specific = [m for m in normalize(tags) if m != "COMMON"] or _families(name)
    return ",".join(specific) or ("COMMON" if tags else "未标注")


def matches_query_models(tags: str, want: list) -> bool:
    """纯通用、无标签沿用原策略；有具体机型时以具体机型为准。"""
    if not want:
        return True
    fams = normalize(tags)
    return not fams or fams == ["COMMON"] or any(f in want for f in fams)


@lru_cache(maxsize=1024)
def sql_model_match(tags, wanted):
    """供 SQLite 在 LIMIT 前按完整标签筛选。同一份手册的分段共用结果。"""
    return matches_query_models(tags, wanted.split(","))


def model_factor(tags: str, query: str = "") -> float:
    fams = [m for m in normalize(tags) if m != "COMMON"]
    if not fams:
        return 1.0
    other = float(os.getenv("OTHER_MODEL_FACTOR", "0.5"))
    want = models_in_query(query)
    if want:
        return 1.0 if any(f in want for f in fams) else other
    prim = _primary()
    best = other
    for f in fams:
        if f in prim:
            best = max(best, 1.0 - 0.2 * prim.index(f))
    return best


COVER_CHARS = 3000          # Word/Excel/文本：开头这么多字算"封面"
BODY_CHARS = 200_000        # 正文抽样上限
BODY_PAGES = 40             # PDF 正文最多均匀抽这么多页
MIN_SCORE = 3               # 证据太少（扫描件、几乎没字）就不下结论


def _sample_text(path) -> tuple:
    """返回 (封面文字, 正文抽样文字)。读不了的格式返回两个空串。"""
    from pathlib import Path
    path = Path(path)
    suf = path.suffix.lower()
    try:
        if suf == ".pdf":
            import fitz
            with fitz.open(str(path)) as doc:
                n = doc.page_count
                cover = "\n".join(doc[i].get_text() for i in range(min(2, n)))
                rest = list(range(2, n))
                if len(rest) > BODY_PAGES:
                    step = len(rest) / BODY_PAGES
                    rest = [rest[int(i * step)] for i in range(BODY_PAGES)]
                body = "\n".join(doc[i].get_text() for i in rest)
            return cover, body[:BODY_CHARS]
        if suf == ".docx":
            import docx
            d = docx.Document(str(path))
            parts = [d.core_properties.title or "", d.core_properties.subject or ""]
            for sec in d.sections:                       # 页眉页脚里常有机型和文档编号
                for hf in (sec.header, sec.footer):
                    parts.extend(pp.text for pp in hf.paragraphs)
            parts.extend(pp.text for pp in d.paragraphs)
            for t in d.tables:
                for row in t.rows:
                    parts.extend(c.text for c in row.cells)
                if sum(map(len, parts)) > BODY_CHARS:
                    break
            text = "\n".join(x for x in parts if x)
            return text[:COVER_CHARS], text[COVER_CHARS:BODY_CHARS]
        if suf == ".xlsx":
            import openpyxl
            wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
            parts, size = list(wb.sheetnames), 0
            for ws in wb.worksheets:
                for row in ws.iter_rows(values_only=True):
                    line = " ".join(str(v) for v in row if v is not None)
                    if line:
                        parts.append(line); size += len(line)
                    if size > BODY_CHARS:
                        break
                if size > BODY_CHARS:
                    break
            wb.close()
            text = "\n".join(parts)
            return text[:COVER_CHARS], text[COVER_CHARS:BODY_CHARS]
        if suf in (".md", ".txt", ".csv"):
            text = path.read_text(errors="ignore")[:BODY_CHARS]
            return text[:COVER_CHARS], text[COVER_CHARS:]
    except Exception as e:
        print(f"    （读内容判断机型失败，退回路径规则：{type(e).__name__}: {e}）")
    return "", ""


def infer_model_from_content(path) -> tuple:
    """读文件内容判断机型。返回 (标签 或 "", 依据说明)。

    依据从强到弱：
      1. 封面（PDF 前 2 页 / 文档开头）写的机型、Nikon 文档编号里的机型 —— 有就只认这些；
      2. 否则数正文抽样里各机型出现的次数，取最多的那个，
         次数达到最多者 30% 以上的也一起标上（真正的多机型通用资料）。
    证据不足返回 ("", 原因)，由调用方退回路径/文件名规则。
    """
    cover, body = _sample_text(path)
    if not cover.strip() and not body.strip():
        return "", "抽不出文字"
    cover, body = _JOINED.sub(" ", cover), _JOINED.sub(" ", body)
    strong = {}
    for m in DOC_NO.finditer(cover + "\n" + body):
        for fam in _families(m.group(1)):
            strong[fam] = strong.get(fam, 0) + 1
    for fam, pat in CONTENT:
        n = len(pat.findall(cover))
        if n:
            strong[fam] = strong.get(fam, 0) + n
    if strong:
        tags = _sort_tags(strong)
        return ",".join(tags), "封面/文档编号：" + "，".join(f"{k}×{v}" for k, v in strong.items())
    counts = {fam: len(pat.findall(body)) for fam, pat in CONTENT}
    counts = {k: v for k, v in counts.items() if v}
    if not counts or max(counts.values()) < MIN_SCORE:
        return "", "正文机型字样太少" + (f"（{counts}）" if counts else "")
    top = max(counts.values())
    tags = _sort_tags([k for k, v in counts.items() if v >= max(MIN_SCORE, 0.3 * top)])
    return ",".join(tags), "正文次数：" + "，".join(f"{k}×{v}" for k, v in counts.items())


def infer_model_for_file(path, rel_paths=None, name: str = "", *, default=None) -> tuple:
    """内容优先。通用目录合并内容、文件名证据，无证据只保留 COMMON。"""
    from pathlib import Path
    name = name or Path(path).name
    rel_paths = rel_paths or [str(path)]
    tag, why = infer_model_from_content(path)
    if any(d in (rp or "") for rp in rel_paths for d in _common_dirs()):
        tags = _sort_tags(["COMMON", *_families(name), *normalize(tag)])
        return ",".join(tags), f"通用资料目录及文件名（{why}）"
    if tag:
        return tag, why
    return infer_model_multi(rel_paths, name, default=default), f"按路径/文件名（{why}）"


def infer_model_multi(rel_paths, name: str = "", *, default=None) -> str:
    """同名文件合并各路径证据；全部无法推断时才给默认值。"""
    tags = []
    for rp in (rel_paths or [""]):
        tags.extend(infer_model(rp, name, default="").split(","))
    return ",".join(_sort_tags(tags)) or (_default() if default is None else default)


def mirror_paths(mirror, name: str) -> list:
    """镜像目录里所有同名文件的相对路径。"""
    import os
    root = str(mirror)
    out = []
    for d, _, files in os.walk(root):
        if name in files:
            out.append(os.path.relpath(os.path.join(d, name), root))
    return out

"""问答与追线共用的精确编号识别。只在完整编号上判型，不拆板名。"""
import re

from src import diagram_config


# ASCII 边界允许「报ALG-F4205107怎么查」紧邻中文。S207/S207D 是机型，
# 纯数字 8632018 是机台号；旧式 S 码须带横杠，或有 4~5 位数字。
ERROR_CODE_RE = re.compile(
    r"(?<![A-Z0-9])((?:[A-Z]{2,5}-)?[A-Z]\d{7}|"
    r"[EWC]-?\d{3,5}|S-\d{3,5}|S\d{4,5}|P-\d{4,6}|"
    r"ALM-\d{2,4}|SYS-\d{2,4}|STG-[0-9A-F]{2}(?:-[0-9A-F]{2})?)(?![A-Z0-9])",
    re.I | re.ASCII,
)


def extract_error_codes(question: str) -> list[str]:
    """保留控制器前缀，按出现顺序去重。"""
    return list(dict.fromkeys(code.upper() for code in ERROR_CODE_RE.findall(question or "")))


def code_terms(code: str) -> tuple[str, ...]:
    """现场的 ALG-F4205107 在八位码原文里可能只写作 #F4205107H。"""
    suffix = code.rsplit("-", 1)[-1]
    if suffix != code and re.fullmatch(r"[A-Z]\d{7}", suffix):
        return code, suffix
    return (code,)


def matches_code(term: str, text: str) -> bool:
    """trigram 命中的是子串。裸码兜底不能匹配另一控制器的前缀或更长的码。"""
    if not re.fullmatch(r"(?:[A-Z]{2,5}-)?[A-Z]\d{7}", term):
        return True  # 保留 STG-29 命中 STG-29-80 等原有规则
    return bool(re.search(rf"(?<![A-Z0-9-]){re.escape(term)}H?(?![A-Z0-9])", text, re.I | re.ASCII))


_TOKEN = re.compile(r"[A-Z0-9]+(?:-[A-Z0-9]+)*")
# 线表里板名也可能带单字母修订后缀，不能截成别的板。排除 wafer-stage 等普通词。
_BOARD = re.compile(r"[A-Z]{2,}-(?=[A-Z0-9-]*\d)[A-Z0-9]+(?:-[A-Z0-9]+)*")
_NON_BOARD = re.compile(r"NSR-.*|FX-\d{3,4}[A-Z]?|(?:SN|SERIAL)-\d+|(?:AR|EX)-X6")


def _is_board(token: str) -> bool:
    return bool(_BOARD.fullmatch(token) and not ERROR_CODE_RE.fullmatch(token)
                and not _NON_BOARD.fullmatch(token))


def extract_board_names(text: str) -> list[str]:
    """线表使用完整板名，即使图纸索引不支持该后缀也不能退回局部编号。"""
    return list(dict.fromkeys(t for t in _TOKEN.findall((text or "").upper()) if _is_board(t)))


def without_board_names(text: str) -> str:
    """按完整 token 屏蔽板名，保留同一字段中的独立接头。"""
    return _TOKEN.sub(lambda m: "/" if _is_board(m[0]) else m[0], text.upper())


def extract_diagram_identifiers(question: str) -> list[str]:
    """沿用图纸建索引的类型和最短长度。报警码、机型和零碎子串不进图纸通道。"""
    out = []
    for token in _TOKEN.findall((question or "").upper()):
        if len(token) < diagram_config.MIN_TOKEN_LEN or ERROR_CODE_RE.fullmatch(token):
            continue
        for kind, rx in diagram_config.IDENTIFIER_PATTERNS:
            if rx.fullmatch(token) and (kind != "board_name" or _is_board(token)):
                out.append(token)
                break
    return list(dict.fromkeys(out))

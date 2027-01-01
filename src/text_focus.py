"""全文检索和错误码工具共用的命中片段。"""
import re

SEARCH_SNIPPET_CHARS = 1200
ERROR_SNIPPET_CHARS = 1600


# 兼容带列对齐标记、两侧省略竖线的 Markdown 表格。
_TABLE_HEADER = re.compile(
    r"^[^|\n]*\|.*\n[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)+\|?[ \t]*\r?\n",
    re.MULTILINE,
)


def _focus_text(text: str, query: str, max_chars: int) -> str:
    """以命中位置为中心截取原文，表头和分隔行也计入字符上限。"""
    if not text or max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text

    # 优先完整短语。多词分散或 OR 降级时，选正文中命中的最长关键词。
    phrase = (query or "").strip().strip('"')
    terms = sorted(phrase.replace('"', " ").split(), key=len, reverse=True)
    for term in dict.fromkeys([phrase, *terms]):
        hit = re.search(re.escape(term), text, re.IGNORECASE) if term else None
        if hit:
            break
    else:
        return text[:max_chars]

    header = _TABLE_HEADER.search(text, 0, hit.start())
    prefix, offset = "", 0
    if header and len(header[0]) + len(hit[0]) <= max_chars:
        prefix, offset = header[0], header.end()
    width = max_chars - len(prefix)
    start = hit.start() - max(0, width - len(hit[0])) // 2
    start = max(offset, min(start, len(text) - width))

    # 错误码常在第一列。必要时右移，避免截断同一行末尾的 Action。
    row_start = text.rfind("\n", 0, hit.start()) + 1
    row_end = text.find("\n", hit.end())
    if row_end < 0:
        row_end = len(text)
    if row_end - row_start <= width and "|" in text[row_start:row_end]:
        start = max(row_end - width, min(start, row_start))
        end = start + width
        # 省去两端不完整的表格行，避免单元格错列。
        if start > 0:
            start = text.index("\n", start - 1) + 1
        if end < len(text):
            end = text.rindex("\n", start, end + 1)
        return prefix + text[start:end]
    return prefix + text[start:start + width]

"""只读本地调试履历。仅打开工作簿目录、共享字符串和工作表 XML，不读取绘图、媒体或外链。"""
import posixpath
import re
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime
from typing import BinaryIO, Iterator
from zipfile import ZipFile

from openpyxl.utils.cell import column_index_from_string
from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH, from_excel


@dataclass(frozen=True)
class WorklogRow:
    sheet: str
    row: int
    date: str = ""
    model: str = ""
    sn: str = ""
    owner: str = ""
    stage: str = ""
    task: str = ""
    content: str = ""
    fault: str = ""
    resolved: str = ""
    cause: str = ""
    parts: str = ""
    parts_source: str = ""
    borrowed_sn: str = ""
    returned: str = ""
    status: str = ""
    remarks: str = ""


_HEADERS = {
    "日期": "date", "机台型号": "model", "机台sn": "sn", "sn": "sn", "parf": "sn",
    "作业负责人": "owner", "负责人": "owner", "装机阶段": "stage", "作业名称": "task",
    "作业内容": "content", "作业信息": "content", "故障信息": "fault", "问题是否解决": "resolved",
    "最终问题原因": "cause", "parts": "parts", "备件料号及型号": "parts", "备件来源": "parts_source",
    "借用机台sn": "borrowed_sn", "是否归还": "returned", "状态": "status", "备注": "remarks",
}
_HEADER_LIMIT = 30
_DISPIMG = re.compile(r"\bDISPIMG\s*\(", re.I)


def _header(cells):
    fields = {}
    for column, text in cells.items():
        key = unicodedata.normalize("NFKC", text).casefold()
        key = re.sub(r"\s+|_x000d_|\([^)]*\)", "", key)
        if key in _HEADERS:
            fields.setdefault(_HEADERS[key], column)
    # 同名工作表可能是 ATP DATA。用同一行的字段组合识别，排除计划、分析和备件等表。
    if ({"date", "fault", "content"} <= fields.keys()
            and fields.keys() & {"model", "sn"}
            and fields.keys() & {"resolved", "cause", "status"}):
        return fields
    return None


def _day(text, epoch):
    s = unicodedata.normalize("NFKC", text)
    match = re.match(r"^(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})(?!\d)", s)
    try:
        if match:
            return date(*map(int, match.groups())).isoformat()
        if re.fullmatch(r"\d{8}", s):
            return date.fromisoformat(s).isoformat()
        # 日期列也可能是未设单元格样式的 Excel 序列数。按工作簿的 1900/1904 纪元换算。
        if re.fullmatch(r"\d+(?:\.\d+)?", s):
            value = from_excel(float(s), epoch=epoch)
            if isinstance(value, datetime):
                return value.date().isoformat()
    except (ValueError, OverflowError):
        pass
    return text


def _records(stream, container, record):
    """逐条释放 <row> 或 <si>，读至文档末尾以发现截断的 XML。"""
    parent = None
    for event, elem in ET.iterparse(stream, events=("start", "end")):
        tag = elem.tag.rpartition("}")[2]
        if tag == container:
            parent = elem if event == "start" else None
        elif event == "end" and tag == record and parent is not None:
            yield elem
            parent.clear()
        elif event == "end" and parent is None:
            elem.clear()


def _rich_text(element):
    # 普通文本 <t> 和富文本 <r><t>，不拼入拼音标注 <rPh>。
    return "".join(part.text or "" for part in element.findall("{*}t") + element.findall("{*}r/{*}t"))


def _value(cell, strings):
    kind = cell.get("t")
    if kind == "e" or _DISPIMG.search(cell.findtext("{*}f", "")):
        return ""  # 缓存值也可能是图片 ID 或错误码
    if kind == "inlineStr":
        inline = cell.find("{*}is")
        text = _rich_text(inline) if inline is not None else ""
    else:
        text = cell.findtext("{*}v", "")
        if kind == "s" and text:
            index = int(text)
            if not 0 <= index < len(strings):
                raise ValueError("无效的共享字符串索引")
            text = strings[index]
    text = text.strip()
    return "" if _DISPIMG.search(text) else text


def _sheet_rows(stream, name, strings, epoch, matched_sheets):
    fields = None
    number = 0
    for row in _records(stream, "sheetData", "row"):
        number = int(row.get("r", number + 1))
        if fields is None and number > _HEADER_LIMIT:
            return
        cells = {}
        column = 0
        for cell in row.findall("{*}c"):
            ref = cell.get("r")
            column = column_index_from_string(ref.rstrip("0123456789")) if ref else column + 1
            cells[column] = _value(cell, strings)
        if fields is None:
            fields = _header(cells)
            if fields and matched_sheets is not None:
                matched_sheets.add(name)
            continue
        values = {key: cells.get(col, "") for key, col in fields.items()}
        if not any(values.values()) or (values["date"] == "日期" and _header(cells)):
            continue
        values["date"] = _day(values["date"], epoch)
        yield WorklogRow(name, number, **values)


def iter_rows(stream: BinaryIO, *, matched_sheets: set[str] | None = None) -> Iterator[WorklogRow]:
    """遍历匹配表头的工作表并保留行号。matched_sheets 也收录仅有表头的空履历。"""
    with ZipFile(stream) as book:
        workbook = ET.fromstring(book.read("xl/workbook.xml"))
        rels = ET.fromstring(book.read("xl/_rels/workbook.xml.rels"))
        links = {rel.attrib["Id"]: rel for rel in rels}
        props = workbook.find("{*}workbookPr")
        mac = props is not None and props.get("date1904", "").lower() in ("1", "true")
        epoch = MAC_EPOCH if mac else WINDOWS_EPOCH
        strings = []
        if "xl/sharedStrings.xml" in book.namelist():
            with book.open("xl/sharedStrings.xml") as source:
                strings = [_rich_text(si) for si in _records(source, "sst", "si")]
        for sheet in workbook.findall("{*}sheets/{*}sheet"):
            rid = next((v for k, v in sheet.items() if k.endswith("}id")), None)
            rel = links[rid]
            if not rel.attrib["Type"].endswith("/worksheet") or rel.get("TargetMode") == "External":
                continue
            path = posixpath.normpath(posixpath.join("xl", rel.attrib["Target"])).lstrip("/")
            if not path.startswith("xl/worksheets/") or not path.endswith(".xml"):
                raise ValueError("无效的工作表路径")
            with book.open(path) as source:
                yield from _sheet_rows(source, sheet.attrib["name"], strings, epoch, matched_sheets)

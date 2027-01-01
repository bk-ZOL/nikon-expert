"""只用临时合成的调试履历，验证表头识别、单元格解析与图片隔离。"""
import struct
import xml.etree.ElementTree as ET
import zlib
from datetime import date, datetime
from io import BytesIO
from zipfile import ZipExtFile, ZipFile

import pytest
from openpyxl import Workbook
from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH, to_excel

from src.worklog_xlsx import WorklogRow, iter_rows


HEAD = ["日期", "机台型号", "机台SN", "作业负责人", "装机阶段 （改造，Move in，动力，DK,电调，精度等）",
        "作业名称", "作业内容", "故障信息（故障代码写全）", "问题是否解决", "最终问题原因", "parts",
        "备件来源 （领用，借用）", "借用机台SN", "是否归还 （新品归还、维修归还）",
        "状态（Open/Close/pending）", "备注", "附件"]
DATA = [datetime(2026, 3, 2, 15), "TEST-1", "0001", "A", "测试", "测试任务", "更换测试件", "测试异常",
        "是", "测试件损坏", "P1", "借用", "0002", "否", "Close", "已复测", "附件一"]


def _save(wb):
    stream = BytesIO()
    wb.save(stream)
    return stream


@pytest.mark.parametrize(("name", "variant"), [
    ("Sheet1", {}),
    ("调试履历", {2: "SN", 3: "负责人", 6: "作业信息", 7: "故障信息 （故障代码写全）",
                10: "备件料号及型号", 14: "状态 （Open/Close/pending）"}),
    ("调机履历表", {2: "Parf", 4: "装 机阶段\n(改造)", 7: "故 障信息\n (故障代码写全)",
                10: "PARTS", 14: "状态 (Open/Close/pending)"}),
    ("未来命名", {2: "机台　ＳＮ", 6: " 作业\n信息 ", 7: "故障信息_x000D_（故障代码写全）"}),
])
def test_variants_and_reordered_headers(name, variant):
    wb = Workbook()
    sheet = wb.active
    sheet.title = name
    sheet.append(["调试记录"])
    sheet.append([])
    sheet.append([variant.get(i, HEAD[i]) for i in reversed(range(len(HEAD)))])
    sheet.append(list(reversed(DATA)))
    assert list(iter_rows(_save(wb))) == [
        WorklogRow(name, 4, "2026-03-02", *DATA[1:16])
    ]


def test_sheet_selection_by_headers_and_empty_history():
    wb = Workbook()
    wb.active.title = "Schedule"
    wb.active.append(["日期", "机台型号", "作业内容", "状态"])
    for name in ("调机履历表", "调试履历"):
        sheet = wb.create_sheet(name)
        sheet.append(HEAD)
        sheet.append(DATA)
        sheet.append(HEAD)
    atp = wb.create_sheet("Sheet1")
    atp.append(["ATP DATA"])
    atp.append(["No", "Item", "Specification", "Conditions", "Result", "Comment"])
    atp.append(DATA)
    for name in ("RFQ", "1.RESO", "32.lens flare", "曝光测量程序统计", "调试履历分析", "备件借用", "备件领用"):
        other = wb.create_sheet(name)
        other.append(["故障信息", "最终问题原因", "日期", "借用机台SN", "状态"])
        other.append(DATA)
    wb.create_sheet("仅有表头").append(HEAD)
    matched = set()
    rows = list(iter_rows(_save(wb), matched_sheets=matched))
    assert [(r.sheet, r.row) for r in rows] == [("调机履历表", 2), ("调试履历", 2)]
    assert matched == {"调试履历", "调机履历表", "仅有表头"}


def test_unrelated_sheet_stops_after_header_probe():
    wb = Workbook()
    for _ in range(30):
        wb.active.append(["非履历资料"])
    wb.active.append(HEAD)
    wb.active.append(DATA)
    assert list(iter_rows(_save(wb))) == []


@pytest.mark.parametrize("epoch", [WINDOWS_EPOCH, MAC_EPOCH])
def test_dates_and_sparse_cells(epoch):
    wb = Workbook()
    wb.epoch = epoch
    sheet = wb.active
    sheet.append(["日期", "机台型号", "SN", "作业信息", "故障信息", "状态"])
    for value in (date(2026, 3, 2), to_excel(datetime(2026, 3, 2, 23), epoch), "2026年3月2日",
                  "2026/3/2", "2026.03.02", "20260302", "2026-03-02T23:15:00", "2026/2/30", None):
        sheet.append([value, None, 12, None, "故障", "Open"])
    rows = list(iter_rows(_save(wb)))
    assert [r.date for r in rows] == ["2026-03-02"] * 7 + ["2026/2/30", ""]
    assert all(r.sn == "12" and r.content == r.parts == r.model == "" and r.fault == "故障" for r in rows)


def test_shared_strings_and_wps_cached_image_value():
    wb = Workbook()
    wb.active.append(HEAD)
    wb.active.append(DATA)
    # 模拟 WPS 共享富文本、错误的表格尺寸、相对路径和带缓存值的图片公式。
    stream = BytesIO()
    with ZipFile(_save(wb)) as source, ZipFile(stream, "w") as target:
        rels = source.read("xl/_rels/workbook.xml.rels").replace(b"/xl/worksheets/", b"worksheets/")
        target.writestr("xl/_rels/workbook.xml.rels", rels)
        target.writestr("xl/workbook.xml", source.read("xl/workbook.xml"))
        target.writestr("xl/sharedStrings.xml", """<sst><si><r><t>故障</t></r><r><t>信息</t></r></si>
                        <si><t>零件异常</t><rPh><t>不应计入</t></rPh></si></sst>""")
        target.writestr("xl/worksheets/sheet1.xml", """<worksheet><dimension ref="A1:A1"/><sheetData>
            <row r="2"><c r="A2" t="inlineStr"><is><t>日期</t></is></c>
            <c r="B2" t="str"><v>机台型号</v></c><c r="C2" t="str"><v>作业内容</v></c>
            <c r="D2" t="s"><v>0</v></c><c r="E2" t="str"><v>状态</v></c>
            <c r="F2" t="str"><v>备注</v></c></row>
            <row r="7"><c r="A7" t="d"><v>2026-03-02T00:00:00</v></c>
            <c r="B7" t="str"><v>TEST-1</v></c>
            <c r="C7" t="str"><f>_xlfn.DISPIMG("ID_1",1)</f><v>图片缓存</v></c>
            <c r="D7" t="s"><v>1</v></c><c r="E7" t="e"><v>#NAME?</v></c>
            <c r="F7" t="str"><v>=dispimg("ID_2",1)</v></c></row></sheetData></worksheet>""")
    assert list(iter_rows(stream)) == [WorklogRow("Sheet", 7, "2026-03-02", "TEST-1", fault="零件异常")]


def _fake_png():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 1023, 400, 8, 0, 0, 0, 0)
    pixels = zlib.compress(bytes(1024 * 400), level=0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")


def test_streaming_never_opens_media(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.xlsx"
    wb = Workbook()
    wb.active.append(HEAD)
    for n in range(128):
        wb.active.append(DATA[:15] + [f'=DISPIMG("ID_{n}",1)'])
    wb.save(path)
    png = _fake_png()
    with ZipFile(path, "a") as book:
        for n in range(128):
            book.writestr(f"xl/media/image{n}.png", png)
        book.writestr("xl/cellimages.xml", b"unused")
    assert path.stat().st_size >= 50 * 1024 ** 2

    original = ZipFile.open
    read = ZipExtFile.read
    opened = []

    def checked(self, name, *args, **kwargs):
        opened.append(name)
        assert name in {"xl/workbook.xml", "xl/_rels/workbook.xml.rels", "xl/worksheets/sheet1.xml"}
        return original(self, name, *args, **kwargs)

    def bounded_read(self, n=-1):
        if self.name.startswith("xl/worksheets/"):
            assert n > 0, "不得将整个工作表读入内存"
        return read(self, n)

    monkeypatch.setattr(ZipFile, "open", checked)
    monkeypatch.setattr(ZipExtFile, "read", bounded_read)
    with path.open("rb") as stream:
        rows = iter_rows(stream)
        assert next(rows).remarks == ""
        assert sum(1 for row in rows if row.fault == "测试异常" and not row.remarks) == 127
    assert opened.count("xl/worksheets/sheet1.xml") == 1


def test_corrupt_sheet_raises_instead_of_silently_finishing():
    wb = Workbook()
    wb.active.append(HEAD)
    wb.active.append(DATA)
    stream = BytesIO()
    with ZipFile(_save(wb)) as source, ZipFile(stream, "w") as target:
        for name in source.namelist():
            data = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                data = data.split(b"</worksheet>")[0]
            target.writestr(name, data)
    with pytest.raises(ET.ParseError):
        list(iter_rows(stream))

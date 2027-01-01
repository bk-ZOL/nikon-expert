"""机型识别不依赖镜像、向量或在线模型。"""
import pytest

from src import machine_model as mm, router


@pytest.mark.parametrize("raw, expected", [
    ("NSR-S207D", "S207D"), ("nsr-s307e", "S307E"), ("S208", "S208"),
    ("NSR-S208D", "S208"), ("S205C", "S206D"), ("EX-X6", "S308F"), ("SF140", "SF100"),
    ("SEB10", "S207D"), ("SEB11", "S207D"), ("SEB12", "S207D"),
    ("SEI1", "S307E"), ("SEI2", "S307E"), ("SEI3", "S307E"),
])
def test_recognition_shared_by_query_filename_content_and_metadata(tmp_path, raw, expected):
    assert mm.normalize(raw) == [expected]
    assert mm.models_in_query(f"查{raw}的对准") == [expected]
    assert router.extract_machine_models(f"{raw} 报警") == [expected]
    assert mm.infer_model(name=f"现场_{raw}.pdf", default="") == expected
    path = tmp_path / "guide.md"
    path.write_text(f"机型 {raw}")
    assert mm.infer_model_for_file(path, default="")[0] == expected


@pytest.mark.parametrize("query, expected", [
    ("NSR-S207D 对焦", "S207D"), ("207 对焦", "S207D"), ("SEB10~12 对焦", "S207D"),
    ("SEI1~3 对焦", "S307E"), ("S307 对焦", "S307E"), ("208 对焦", "S208"),
])
def test_model_is_not_a_required_keyword(query, expected):
    assert mm.split_model_query(query) == ("对焦", [expected])


def test_boundaries_and_distinct_models():
    assert mm.models_in_query("4S207D SEI10 SEB120 SEB9 SEI4 E-207 S2080 S207D2") == []
    assert mm.models_in_query("NSR-S207D / S307E") == ["S207D", "S307E"]
    assert mm.infer_model(name="S207DS307E Electrical Circuit Diagram.pdf") == "S207D,S307E"
    assert mm.normalize("NSR-S207D, S206D，S207D") == ["S207D", "S206D"]
    assert mm.normalize("NSR-S630D") == ["S630D"]
    assert mm.matches_query_models("S207D,S206D", ["S206D"])
    assert not mm.matches_query_models("S307E", ["S207D"])
    assert not mm.matches_query_models("S207D2", ["S207D"])
    assert not mm.matches_query_models("COMMON,S207D", ["S307E"])
    assert mm.matches_query_models("COMMON", ["S307E"])
    assert mm.matches_query_models("", ["S307E"])
    assert mm.matches_query_models("S307E", [])


def test_common_keeps_evidence_without_inventing_a_default(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMON_DIRS", "光刻原理,经验分享")
    monkeypatch.setenv("DEFAULT_MACHINE_MODEL", "S308F")
    rel = "光刻原理/我的经验库/S207D_对准.md"
    assert mm.infer_model(rel) == "COMMON,S207D"
    assert mm.infer_model("经验分享", "S207D_对准.md") == "COMMON,S207D"
    assert mm.infer_model_multi([rel], "S207D_对准.md") == "COMMON,S207D"
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    path.write_text("对准步骤")
    assert mm.infer_model_for_file(path)[0] == "COMMON,S207D"
    path = path.with_name("说明.md")
    path.write_text("正文无机型")
    assert mm.infer_model_for_file(path)[0] == "COMMON"
    path.write_text("NSR-S307E")
    assert mm.infer_model_for_file(path)[0] == "COMMON,S307E"
    assert mm.display_model("COMMON,S207D") == "S207D"
    assert mm.display_model("COMMON", "NSR-S207D.pdf") == "S207D"
    assert mm.display_model("") == "未标注"
    assert mm.infer_model("未知/说明.md") == "S308F"
    assert mm.infer_model_multi(["307/说明.md", "未知/说明.md"]) == "S307E"
    assert mm.infer_model("208/说明.md") == "S208"


def test_body_threshold_and_document_number(tmp_path):
    path = tmp_path / "unknown.txt"
    cover = " " * mm.COVER_CHARS
    path.write_text(cover + "NSR-S307E-RF-ELCIRC-R10")
    assert mm.infer_model_from_content(path)[0] == "S307E"
    path.write_text(cover + ("S208 " * 3) + " S207D")
    assert mm.infer_model_from_content(path)[0] == "S208"

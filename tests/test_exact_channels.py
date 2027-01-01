"""编号识别和规则路由的纯离线测试。"""
import pytest

from src import exact_channels as exact, router


@pytest.mark.parametrize("code", [
    "ALG-F4205107", "F4205107", "AB-Z1234567", "ABCDE-Z1234567",
    "E-5301", "S-123", "S12345", "ALM-21", "STG-29-80",
])
def test_error_codes_next_to_chinese_stay_out_of_diagrams(code):
    query = f"查{code.lower()}含义"
    assert router.ERROR_CODE_RE.fullmatch(code)
    assert router.extract_error_codes(query) == [code]
    assert router.classify_query(query) == "exact"
    assert router.auto_mode(query) == "troubleshoot"
    assert not router.is_circuit_query(query)
    assert not exact.extract_board_names(query)


@pytest.mark.parametrize("query", ["S207", "S207D", "NSR-S307E", "FX-1234", "8632018", "机台SN-8632018"])
def test_machine_models_and_serial_numbers_are_not_identifiers(query):
    assert not router.extract_error_codes(query)
    assert not exact.extract_board_names(query)
    assert not router.is_circuit_query(query)
    assert router.classify_query(query) != "exact"
    assert router.auto_mode(query) == "qa"


def test_seven_digit_code_must_be_a_complete_identifier():
    assert not exact.extract_error_codes("F420510、F42051078、AF4205107、F4205107X")


def test_mixed_question_keeps_codes_and_entities_without_partial_tokens():
    query = ("S207D机台8632018报ALG-F4205107，AIS对准异常，"
             "检查 IU-DRV1-X4P 后又报alg-f4205107 和 STG-29-80")
    assert exact.extract_error_codes(query) == ["ALG-F4205107", "STG-29-80"]
    assert exact.extract_diagram_identifiers(query) == ["IU-DRV1-X4P"]
    terms = set(router.extract_key_terms(query))
    assert {"AIS", "对准"} <= terms
    assert terms.isdisjoint({"ALG", "F4205107", "STG", "IU", "DRV1", "X4P", "S207D"})
    assert not router.extract_key_terms("ALG-F2205107、IU-F220-X4P")


def test_boards_and_wires_use_full_indexed_identifiers_only():
    query = "查iu-drv1-x4p，4S095-884、7214A2W-E、J7544B、CN12、CN1、PS1、IU-DRV1-X4P"
    assert exact.extract_board_names(query) == ["IU-DRV1-X4P"]
    assert exact.extract_diagram_identifiers(query) == [
        "IU-DRV1-X4P", "4S095-884", "7214A2W-E", "J7544B", "CN12",
    ]
    assert not router.extract_error_codes(query)
    assert router.classify_query(query) == "exact"
    assert router.auto_mode(query) == "qa"


def test_board_revision_never_falls_back_to_the_shorter_name():
    query = "IU-DRV1-X4P-B"
    assert exact.extract_board_names(query) == [query]
    assert "IU-DRV1-X4P" not in exact.extract_diagram_identifiers(query)


@pytest.mark.parametrize("query", ["接哪块板", "连到哪", "IU-DRV1-X4P", "7214A2", "4S095-884"])
def test_wiring_intent_or_identifier_alone_keeps_diagram_weight(query):
    assert router.is_circuit_query(query)

"""离线验证线表的起点选择和跨页追线，不读取实际图册或索引。"""
import sqlite3
from contextlib import closing

import pytest

from src import netlist_trace as netlist


@pytest.fixture
def edges(tmp_path, monkeypatch):
    path = tmp_path / "netlist.db"
    monkeypatch.setenv("NETLIST_DB", str(path))
    monkeypatch.setenv("FTS_DB_PATH", str(tmp_path / "missing.db"))
    monkeypatch.setattr(netlist, "_NET", {"mtime": None})
    with closing(sqlite3.connect(path)) as db:
        db.execute("""CREATE TABLE edges (
            doc_name, page, figure_title, cable,
            a_conn, a_mate, a_device, a_device_no, a_ref,
            b_conn, b_mate, b_device, b_device_no, b_ref, wires, model)""")

        def add(page, a, b, cable="", device="", mate="", device_no=""):
            db.execute("""INSERT INTO edges
                (doc_name, page, a_conn, b_conn, cable, a_device, a_mate, b_device_no)
                VALUES ('线路图', ?, ?, ?, ?, ?, ?, ?)""",
                       (page, a, b, cable, device, mate, device_no))
            db.commit()

        yield add


@pytest.mark.parametrize("query", ["IU-DRV1-X4P", "请查 iu-drv1-x4p 接哪块板"])
def test_board_miss_never_starts_from_parts_or_substrings(edges, query):
    edges(1, "X4P", "CN7", device="IU-PWR2-X4P")
    edges(2, "DRV1", "CN8", device="IU-DRV1-X4P-B")
    edges(3, "CN9", "CN10", device="XX-IU-DRV1-X4P")
    edges(4, "CN11", "CN12", device="IU-DRV1-X4PA")

    result = netlist.trace(query)
    assert "未命中" in result and "原图" in result
    assert "nikon_view_diagram" in result
    assert "IU-PWR2-X4P" not in result and "线路图" not in result


@pytest.mark.parametrize("field", ["device", "device_no", "mate", "a"])
def test_exact_board_on_either_end_does_not_link_by_shared_suffix(edges, field):
    row = {"a": "J7544B", field: "IU-DRV1-X4P"}
    edges(5, b="CN2", **row)
    edges(5, "IU-PWR2-X4P", "CN8")
    edges(5, "X4P", "CN9")

    result = netlist.trace("iu-drv1-x4p连到哪")
    assert "IU-DRV1-X4P" in result and "CN2" in result
    assert "IU-PWR2-X4P" not in result and "CN9" not in result


def test_boards_with_the_same_local_connectors_are_not_merged(edges):
    edges(1, "CN1", "CN2", device="IU-PWR2-X4P")
    edges(2, "CN1", "CN2", device="IU-DRV1-X4P")

    result = netlist.trace("IU-DRV1-X4P")
    assert "第 2 页" in result and "IU-PWR2-X4P" not in result


def test_board_in_connector_field_keeps_adjacent_connectors_separate():
    assert netlist.keys_of("J7544B IU-DRV1-X4P CN1") == {"J/P7544B", "CN1"}


@pytest.mark.parametrize("query", ["P7544B", "4S095-884", "Controller"])
def test_connector_cable_and_plain_device_still_trace(edges, query):
    edges(1, "J7544B", "J7554A", "4S095-884", device="Robot Controller")
    edges(2, "P7554A", "CN7", "4S095-890")
    edges(2, "CN7", "CN8")
    edges(3, "CN7", "CN9")

    result = netlist.trace(query)
    assert "4S095-884" in result and "4S095-890" in result
    assert "CN8" in result and "CN9" not in result
    assert "CN9" in netlist.trace("CN7")

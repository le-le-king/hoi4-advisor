# -*- coding: utf-8 -*-
"""离线用例：reader 版（reader.py）——读快照文件的几种形状、过期/没游戏时返回 None。"""

import importlib
import importlib.util
import json
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    pkg_name = "hoi4_advisor"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(ROOT)]
        sys.modules[pkg_name] = pkg
    full = f"{pkg_name}.{name}"
    if full in sys.modules:
        return sys.modules[full]
    spec = importlib.util.spec_from_file_location(full, ROOT / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[full] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def src(tmp_path):
    R = _load("reader")
    s = R.ReaderSource(tmp_path, log=lambda m: None, get_cfg=lambda: {"reader_mode": True})
    s.outdir.mkdir(parents=True)
    now = time.time()
    (s.outdir / "provinces.json").write_text(json.dumps({
        "ok": True, "stamp": now, "elapsed_ms": 120, "skipped": 3,
        "prov_ctrl": [[10, 1], [11, 2], [12, 0]], "prov_units": [[10, 4], [11, 0]],
        "counts": {"1": 1, "2": 1}}), encoding="utf-8")
    (s.outdir / "fronts.json").write_text(json.dumps({
        "ok": True, "stamp": now,
        "fronts": [{"id": 2, "addr": 4608, "owner": 1, "side_a": [10],
                    "secs": [{"idx": 0, "sid": 1, "own": [10], "pairs": [11]}]}]}), encoding="utf-8")
    (s.outdir / "units.json").write_text(json.dumps({
        "ok": True, "stamp": now,
        "countries": [{"id": 1, "addr": 5120, "short": "德国",
                       "units": [{"id": 7, "prov": 10}, {"id": 8, "prov": 10}, {"id": 9, "prov": 11}]},
                      {"id": 2, "addr": 5376, "short": "波兰", "units": [{"id": 30, "prov": 12}]}],
        "battles": [{"prov": 11, "att": [9], "def": []}]}), encoding="utf-8")
    return R, s


def test_control_map_shape(src):
    _R, s = src
    cm = s.control_map(max_age=60)
    assert cm and cm["ok"] and cm["reader"]
    assert cm["prov_ctrl"] == {10: 1, 11: 2}            # 控制国 0 的不算
    assert cm["prov_units"] == {10: 4}
    assert cm["names"] == {"1": "德国", "2": "波兰"}
    assert cm["elapsed"] == pytest.approx(0.12)


def test_fronts_and_units(src):
    _R, s = src
    rows = s.fronts(max_age=60)
    assert rows and rows[0]["owner"] == 1 and rows[0]["secs"][0]["own"] == [10]
    assert s.units_by_prov(max_age=60) == {10: {1: 2}, 11: {1: 1}, 12: {2: 1}}
    # 跟 DLL 版同一形状：键是国家地址
    assert s.units_by_prov_addresses(max_age=60) == {10: {5120: 2}, 11: {5120: 1}, 12: {5376: 1}}


def test_stale_or_not_ok_returns_none(src):
    _R, s = src
    assert s.control_map(max_age=0.0) is None            # 过期
    (s.outdir / "fronts.json").write_text(json.dumps({"ok": False, "stamp": time.time(),
                                                       "error": "hoi4.exe not running"}), encoding="utf-8")
    assert s.fronts(max_age=60) is None                  # 游戏没开
    assert s.fronts(max_age=60) is None
    assert (s.outdir / "units.json").is_file()
    s._get_cfg = lambda: {"reader_mode": False}
    assert s.control_map(max_age=60) is None              # 关着就当没有
    st = s.status()
    assert st["enabled"] is False and set(st["alive"]) == {"provinces", "fronts", "units"}

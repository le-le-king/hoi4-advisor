# -*- coding: utf-8 -*-
"""离线用例：国策树（focustree.py）——解析国策文件、本地化、天数/前置/解锁；事件弹窗分类（events.py）。

用合成的国策文件和本地化，不依赖真实游戏目录，也不依赖宿主 SDK。
"""

import importlib
import importlib.util
import sys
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
def game_dir(tmp_path):
    (tmp_path / "common" / "national_focus").mkdir(parents=True)
    (tmp_path / "localisation" / "simp_chinese").mkdir(parents=True)
    (tmp_path / "localisation" / "english").mkdir(parents=True)
    (tmp_path / "common" / "national_focus" / "test.txt").write_text(
        "focus_tree = {\n"
        "  id = test_tree\n"
        "  country = { factor = 1 tag = GER }\n"
        "  focus = { id = TEST_a cost = 5 x = 1 y = 0 }\n"
        "  focus = { id = TEST_b cost = 10 x = 1 y = 1 prerequisite = { focus = TEST_a } "
        "mutually_exclusive = { focus = TEST_c } }\n"
        "  focus = { id = TEST_c cost = 10 x = 2 y = 1 prerequisite = { focus = TEST_a } }\n"
        "  focus = { id = TEST_d cost = 3 x = 1 y = 2 prerequisite = { focus = TEST_b focus = TEST_c } }\n"
        "}\n", encoding="utf-8")
    (tmp_path / "localisation" / "simp_chinese" / "focus_l_simp_chinese.yml").write_text(
        "l_simp_chinese:\n"
        ' TEST_a:0 "第一步"\n'
        ' TEST_b:0 "进军某地"\n'
        ' TEST_d:0 "$TEST_a$之后"\n', encoding="utf-8")
    (tmp_path / "localisation" / "english" / "focus_l_english.yml").write_text(
        "l_english:\n"
        ' TEST_a:0 "Step one"\n'
        ' TEST_c:0 "Other branch"\n', encoding="utf-8")
    return tmp_path


def test_focus_tree_parse_and_describe(game_dir):
    F = _load("focustree")
    ft = F.FocusTree(game_dir, None, cache_dir=game_dir / "cache")
    assert ft.load() == 4
    a = ft.describe("第一步", progress_days=10)
    assert a["found"] and a["cost_days"] == 35 and a["done_days"] == 10 and a["remain_days"] == 25
    b = ft.describe("进军某地")
    assert b["prereq"] == [["第一步"]] and b["mutex"] == ["Other branch"]   # 英文只做兜底
    assert sorted(b["unlocks"]) == ["第一步之后"]                              # $TEST_a$ 已换成中文
    d = ft.describe("第一步之后")
    assert d["prereq"] == [["进军某地", "Other branch"]]
    assert not ft.describe("不存在")["found"]
    assert "要 35 天" in ft.fmt(a) and "还剩 25 天" in ft.fmt(a)
    ft2 = F.FocusTree(game_dir, None, cache_dir=game_dir / "cache")
    ft2.load()
    assert ft2.source.startswith("缓存")


def test_event_popup_classify():
    E = _load("events")

    def row(text, x0, y0, x1, y1):
        return {"text": text, "score": 1.0, "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                "cx": (x0 + x1) // 2, "cy": (y0 + y1) // 2, "h": y1 - y0}

    rows = [row("但泽或战争", 300, 30, 470, 70),
            row("波兰拒绝了我们关于但泽的最后通牒，历史给了我们一个机会。", 40, 110, 750, 140),
            row("现在轮到我们把握它。", 40, 150, 400, 180),
            row("宣战", 300, 250, 370, 290),
            row("退让", 300, 320, 370, 360)]
    p = E.EventWatcher._classify(rows, (300, 20, 940, 620), 1280, 800)
    assert p["title"] == "但泽或战争"
    assert p["options"] == ["宣战", "退让"]
    assert len(p["body"]) == 2

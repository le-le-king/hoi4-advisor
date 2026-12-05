"""国策树（0.17.2）：从游戏的 common/national_focus/*.txt 读每个国策的天数、前置、互斥、位置，
配简中本地化把名字对上。给 hoi4_focus 用：现在在研的国策还要几天、完成后会解锁什么。

为什么需要它：内存里只读得到「名字」和「进度累积值」（一天涨一点），读不到国策要多少天、
前置是谁、后面接什么。这些都在游戏文件里写死着，读一次缓存起来（按游戏目录 + 文件时间）。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import pdx_parser

_VAR = re.compile(r"\[[^\]]+\]")
_COLOR = re.compile(r"§[A-Za-z!#0-9]")
_LOCVAR = re.compile(r"\$([^$]+)\$")


def _resolve_locvars(text: str, table: dict[str, str]) -> str:
    """$GER_demand_memel$ 这种本地化变量：能查到就换成文字，查不到去掉。"""
    def sub(m):
        key = m.group(1).strip()
        return table.get(key, "") if key else ""
    return _LOCVAR.sub(sub, str(text or ""))


def norm_name(text: str) -> str:
    """跟内存里读到的名字对齐：去掉 [Get…] 变量和 § 颜色码，压空白。"""
    text = _VAR.sub("…", str(text or ""))
    text = _COLOR.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def _as_list(v) -> list:
    return v if isinstance(v, list) else ([] if v is None else [v])


_LOC_LINE = re.compile(r'^\s*([^\s:#]+):\s*\d*\s*"(.*)"\s*$')


def load_focus_loc(game_dir: Path | None) -> dict[str, str]:
    """国策的本地化：localisation/<语言>/*focus_l_<语言>.yml（本体 + 各 DLC 的，简中优先，再英文；
    replace/ 目录后加载覆盖）。资料库那份 Localisation 只有国名/州名，所以这里单独读。
    yml 一行一条 ` KEY:0 "text"`（0 是版本号），text 里可能有 \\" 和 \\n。
    """
    if not game_dir:
        return {}
    files: list[Path] = []
    for lang in ("simp_chinese", "english"):
        base = game_dir / "localisation" / lang
        if base.is_dir():
            files.extend(sorted(p for p in base.glob("*focus_l_*.yml") if "focus_filter" not in p.name))
        rep = game_dir / "localisation" / "replace" / lang
        if rep.is_dir():
            files.extend(sorted(p for p in rep.glob("*focus_l_*.yml") if "focus_filter" not in p.name))
    table: dict[str, str] = {}
    for f in files:
        try:
            text = f.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        english = "english" in f.name          # 英文只做兜底：简中没有的键才用
        for line in text.splitlines():
            m = _LOC_LINE.match(line)
            if not m:
                continue
            val = m.group(2).replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
            if english:
                table.setdefault(m.group(1), val)
            else:
                table[m.group(1)] = val
    return table


class _LocAdapter:
    def __init__(self, table: dict[str, str]) -> None:
        self.table = table

    def get(self, key: str, default: str = "") -> str:
        return self.table.get(key, default)


class FocusTree:
    def __init__(self, game_dir: str | Path | None, loc=None, cache_dir: str | Path | None = None) -> None:
        self.game_dir = Path(game_dir) if game_dir else None
        self.loc = _LocAdapter(load_focus_loc(self.game_dir))
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.focus: dict[str, dict] = {}
        self.by_name: dict[str, str] = {}
        self.source = ""

    # ── 加载 ────────────────────────────────────

    def load(self) -> int:
        if not self.game_dir:
            self.source = "没有游戏目录"
            return 0
        folder = self.game_dir / "common" / "national_focus"
        if not folder.is_dir():
            self.source = f"没有 {folder}"
            return 0
        files = sorted(folder.glob("*.txt"))
        stamp = max((f.stat().st_mtime for f in files), default=0.0)
        if self._load_cache(len(files), stamp):
            return len(self.focus)
        t0 = time.time()
        for f in files:
            try:
                tree = pdx_parser.parse(f.read_text(encoding="utf-8-sig", errors="replace"))
            except Exception:  # noqa: BLE001 一个文件坏了不影响别的
                continue
            for ft in _as_list(tree.get("focus_tree")):
                if not isinstance(ft, dict):
                    continue
                for fo in _as_list(ft.get("focus")):
                    if not isinstance(fo, dict) or not fo.get("id"):
                        continue
                    fid = str(fo["id"])
                    prereq: list[list[str]] = []
                    for pr in _as_list(fo.get("prerequisite")):
                        if isinstance(pr, dict):
                            group = [str(x) for x in _as_list(pr.get("focus"))]
                            if group:
                                prereq.append(group)
                    mutex = []
                    for mx in _as_list(fo.get("mutually_exclusive")):
                        if isinstance(mx, dict):
                            mutex.extend(str(x) for x in _as_list(mx.get("focus")))
                    try:
                        cost = float(fo.get("cost") or 0)
                    except (TypeError, ValueError):
                        cost = 0.0
                    self.focus[fid] = {
                        "id": fid,
                        "name": norm_name(_resolve_locvars(self.loc.get(fid, ""), self.loc.table)),
                        "cost_days": int(round(cost * 7)),
                        "prereq": prereq,
                        "mutex": mutex,
                        "x": fo.get("x"), "y": fo.get("y"),
                        "tree": str(ft.get("id") or ""),
                    }
        for fid, fo in self.focus.items():
            if fo["name"]:
                self.by_name.setdefault(fo["name"], fid)
        self.source = f"{len(files)} 个国策文件（{len(self.focus)} 条国策，{time.time() - t0:.1f} 秒）"
        self._save_cache(len(files), stamp)
        return len(self.focus)

    def _cache_path(self):
        return (self.cache_dir / "focus_tree.json") if self.cache_dir else None

    def _load_cache(self, nfiles: int, stamp: float) -> bool:
        p = self._cache_path()
        if not p or not p.is_file():
            return False
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if int(raw.get("files") or 0) != nfiles or abs(float(raw.get("stamp") or 0) - stamp) > 1:
                return False
            self.focus = {k: dict(v, prereq=[list(g) for g in v.get("prereq") or []])
                          for k, v in (raw.get("focus") or {}).items()}
            self.by_name = {v["name"]: k for k, v in self.focus.items() if v.get("name")}
            self.source = f"缓存（{len(self.focus)} 条国策）"
            return True
        except Exception:  # noqa: BLE001 缓存坏了就重读
            return False

    def _save_cache(self, nfiles: int, stamp: float) -> None:
        p = self._cache_path()
        if not p:
            return
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"files": nfiles, "stamp": stamp, "focus": self.focus},
                                      ensure_ascii=False), encoding="utf-8")
            tmp.replace(p)
        except Exception:  # noqa: BLE001
            pass

    # ── 查 ──────────────────────────────────────

    def find(self, name_or_id: str) -> dict | None:
        key = norm_name(name_or_id)
        if not key:
            return None
        if key in self.focus:
            return self.focus[key]
        fid = self.by_name.get(key)
        if fid:
            return self.focus[fid]
        # 名字片段：唯一命中才认
        hits = [fid for nm, fid in self.by_name.items() if key in nm]
        if len(hits) == 1:
            return self.focus[hits[0]]
        return None

    def unlocks(self, fid: str) -> list[dict]:
        out = []
        for fo in self.focus.values():
            if any(fid in g for g in fo["prereq"]):
                out.append(fo)
        out.sort(key=lambda f: (f.get("y") if isinstance(f.get("y"), (int, float)) else 0,
                                f.get("x") if isinstance(f.get("x"), (int, float)) else 0))
        return out

    def describe(self, name: str, progress_days: int | None = None) -> dict:
        """一条国策的全部信息；progress_days 给了就算还剩几天。"""
        fo = self.find(name)
        if fo is None:
            return {"found": False, "query": name}
        need = fo["cost_days"]
        done = min(max(int(progress_days or 0), 0), need) if progress_days is not None else None
        prereq_names = [[self.focus[g]["name"] or g for g in grp if g in self.focus] for grp in fo["prereq"]]
        return {
            "found": True, "id": fo["id"], "name": fo["name"] or fo["id"], "cost_days": need,
            "done_days": done,
            "remain_days": (max(need - done, 0) if done is not None else None),
            "pct": (round(100.0 * done / need) if done is not None and need else None),
            "prereq": prereq_names,
            "mutex": [self.focus[m]["name"] or m for m in fo["mutex"] if m in self.focus],
            "unlocks": [f["name"] or f["id"] for f in self.unlocks(fo["id"])],
        }

    def fmt(self, info: dict) -> str:
        if not info.get("found"):
            return f"「{info.get('query')}」在国策树里没对上（可能是 mod 加的，或者名字没读到）"
        s = f"{info['name']}：要 {info['cost_days']} 天"
        if info.get("done_days") is not None:
            s += f"，已 {info['done_days']} 天，还剩 {info['remain_days']} 天（{info['pct']}%）"
        if info.get("prereq"):
            s += "；前置：" + " 且 ".join("/".join(g) for g in info["prereq"])
        if info.get("mutex"):
            s += "；互斥：" + "、".join(info["mutex"])
        if info.get("unlocks"):
            s += "；完成后解锁：" + "、".join(info["unlocks"][:6]) + ("…" if len(info["unlocks"]) > 6 else "")
        return s

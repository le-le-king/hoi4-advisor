"""reader 版（0.17.1）：重活交给外部 hoi4-reader 的三个 exe，插件只读它们写的快照。

为什么：DLL 那条读取路径一条命令 1.3 毫秒、还跟哨兵抢同一把锁，全服版图十几秒、前线归属
十几秒，工具一慢就撞宿主 30 秒看门狗。外部进程直接 ReadProcessMemory 没有这两个问题，
而且一直后台刷着，插件这边永远是读文件。

配置：`reader_mode = true`（默认关）。exe 目录按顺序找：`reader_bin_dir` 配置 →
`<数据目录>/reader_bin` → `<插件目录>/reader_bin`。快照在 `<数据目录>/reader/<角色>.json`。
快照不新鲜（exe 没起来、游戏没开）时所有接口返回 None，调用方退回原来的 DLL 路径——
所以开着 reader 版也不会把功能弄坏，只是慢。
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

ROLES = ("provinces", "fronts", "units")


class ReaderSource:
    def __init__(self, data_dir: Path, log=None, get_cfg=None, plugin_dir: Path | None = None) -> None:
        self._data_dir = Path(data_dir)
        self._log = log or (lambda msg: None)
        self._get_cfg = get_cfg or (lambda: {})
        self._plugin_dir = plugin_dir
        self.outdir = self._data_dir / "reader"
        self.procs: dict[str, subprocess.Popen] = {}
        self._lock = threading.Lock()
        self._last_start = 0.0
        self.enabled_cached = False

    # ── 配置 / 路径 ──────────────────────────────

    def enabled(self) -> bool:
        try:
            self.enabled_cached = bool(self._get_cfg().get("reader_mode", False))
        except Exception:  # noqa: BLE001
            self.enabled_cached = False
        return self.enabled_cached

    def bindir(self) -> Path:
        cfg = {}
        try:
            cfg = self._get_cfg()
        except Exception:  # noqa: BLE001
            pass
        cands = []
        if cfg.get("reader_bin_dir"):
            cands.append(Path(str(cfg["reader_bin_dir"])))
        cands.append(self._data_dir / "reader_bin")
        if self._plugin_dir is not None:
            cands.append(Path(self._plugin_dir) / "reader_bin")
        for c in cands:
            if (c / "hoi4-provinces.exe").is_file():
                return c
        return cands[0]

    def available(self) -> bool:
        return (self.bindir() / "hoi4-provinces.exe").is_file()

    # ── 拉起 / 停掉 ──────────────────────────────

    def ensure_running(self, force: bool = False) -> dict:
        """三个 exe 没在跑就拉起来（不弹窗；游戏没开它们自己空转）。60 秒内不重复拉。"""
        if not self.enabled():
            return {}
        now = time.time()
        with self._lock:
            if not force and now - self._last_start < 60.0:
                return self.alive()
            self._last_start = now
            bindir = self.bindir()
            flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            for role in ROLES:
                p = self.procs.get(role)
                if p is not None and p.poll() is None:
                    continue
                exe = bindir / f"hoi4-{role}.exe"
                if not exe.is_file():
                    self._log(f"reader 版：找不到 {exe}（三个 exe 放到 {self.bindir()} 或数据目录 reader_bin/）")
                    continue
                try:
                    self.outdir.mkdir(parents=True, exist_ok=True)
                    self.procs[role] = subprocess.Popen(
                        [str(exe), "--out", str(self.outdir), "--interval", "1000", "--quiet"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"reader 版：拉起 hoi4-{role}.exe 失败：{type(exc).__name__}: {exc}")
            return self.alive()

    def stop(self) -> None:
        with self._lock:
            for p in self.procs.values():
                if p.poll() is None:
                    p.terminate()
            for p in self.procs.values():
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
            self.procs.clear()

    def alive(self) -> dict[str, bool]:
        return {r: (r in self.procs and self.procs[r].poll() is None) for r in ROLES}

    # ── 快照 ────────────────────────────────────

    def _snap(self, role: str, max_age: float) -> dict | None:
        if not self.enabled():
            return None
        path = self.outdir / f"{role}.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 没有就当没有
            return None
        if not data.get("ok"):
            return None
        age = max(0.0, time.time() - float(data.get("stamp") or 0))
        if age > max_age:
            return None
        data["age"] = age
        return data

    def control_map(self, max_age: float = 60.0) -> dict | None:
        """形状跟 livegame.control_map 一样（prov_ctrl 是 dict、counts 是 {国序号: 省数}）。"""
        snap = self._snap("provinces", max_age)
        if snap is None:
            return None
        prov_ctrl = {int(p): int(c) for p, c in snap.get("prov_ctrl") or [] if c}
        counts: dict[str, int] = {str(k): int(v) for k, v in (snap.get("counts") or {}).items()}
        names = self.country_names()
        out = {"ok": True, "total": len(prov_ctrl), "prov_ctrl": prov_ctrl, "counts": counts,
               "names": names, "skipped": int(snap.get("skipped") or 0),
               "elapsed": float(snap.get("elapsed_ms") or 0) / 1000.0, "error": "",
               "age": snap["age"], "reader": True,
               "prov_units": {int(p): int(n) for p, n in snap.get("prov_units") or [] if n}}
        return out

    def fronts(self, max_age: float = 30.0) -> list[dict] | None:
        """[{id, front(addr), owner, side_a:[省], secs:[{idx, sid, own:[省], pairs:[省]}]}]"""
        snap = self._snap("fronts", max_age)
        if snap is None:
            return None
        return list(snap.get("fronts") or [])

    def units(self, max_age: float = 60.0) -> dict | None:
        snap = self._snap("units", max_age)
        if snap is None:
            return None
        return {"countries": list(snap.get("countries") or []),
                "battles": list(snap.get("battles") or []), "age": snap["age"]}

    def country_names(self) -> dict[str, str]:
        """{国序号: 短名}，给控制图的 names 用（控制图快照里没有名字，从 units 快照拿）。"""
        snap = self._snap("units", 900.0)
        if snap is None:
            return {}
        return {str(int(c["id"])): str(c.get("short") or c.get("full") or f"国{c.get('id')}")
                for c in snap.get("countries") or [] if c.get("id") is not None}

    def units_by_prov(self, max_age: float = 60.0) -> dict[int, dict[int, int]] | None:
        """省 -> {国家序号: 师数}。注意：DLL 那边的键是国家**地址**，这里是序号；
        调用方（任务核对）按序号比。"""
        u = self.units(max_age)
        if u is None:
            return None
        out: dict[int, dict[int, int]] = {}
        for c in u["countries"]:
            cid = int(c["id"])
            for unit in c.get("units") or []:
                prov = int(unit.get("prov") or 0)
                if not prov:
                    continue
                out.setdefault(prov, {})
                out[prov][cid] = out[prov].get(cid, 0) + 1
        return out

    def units_by_prov_addresses(self, max_age: float = 60.0) -> dict[int, dict[int, int]] | None:
        """省 -> {国家**地址**: 师数}——跟 livegame.units_by_prov 的 DLL 版同一形状，
        调用方拿国家地址当键比（哨兵、局势简报都这么用）。快照里每个国家带自己的地址。"""
        u = self.units(max_age)
        if u is None:
            return None
        out: dict[int, dict[int, int]] = {}
        for c in u["countries"]:
            try:
                caddr = int(c.get("addr") or 0)
            except (TypeError, ValueError):
                caddr = 0
            if not caddr:
                continue
            for unit in c.get("units") or []:
                prov = int(unit.get("prov") or 0)
                if not prov:
                    continue
                out.setdefault(prov, {})
                out[prov][caddr] = out[prov].get(caddr, 0) + 1
        return out

    def status(self) -> dict:
        return {"enabled": self.enabled(), "available": self.available(), "bindir": str(self.bindir()),
                "outdir": str(self.outdir), "alive": self.alive(),
                "fresh": {r: (self._snap(r, 30.0) is not None) for r in ROLES}}

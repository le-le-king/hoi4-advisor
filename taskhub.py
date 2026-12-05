"""把「任务清单」「两个浮窗」「叫她」接在一起（0.17.0）。

插件只管三件事：
  hub.register(kind, title, targets=..., meta=...)   每道会动部队的命令登记一条任务
  hub.on_turn(kind, text, reply, err)                 按住说话的一轮：命令窗里多两行
  hub.start()/stop()
其余（每 10 秒核对任务、完成后叫她、刷新任务窗、F11 锁、F12 开关任务窗）都在这里。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from . import tasks as tasks_mod
from .hud import HudWindow


class TaskHub:
    def __init__(self, plugin, data_dir: Path, log=None, lock_key: str = "F11",
                 tasks_key: str = "F12", chat_width: int = 380, tasks_width: int = 330) -> None:
        self._p = plugin
        self._log = log or (lambda msg: None)
        self.chat = HudWindow("命令窗 · 按住 F7 说话", width=chat_width, anchor="right",
                              max_lines=8, log=self._log, class_name="NekoHoi4HudChat")
        self.win = HudWindow("任务窗", width=tasks_width, anchor="left",
                             max_lines=10, log=self._log, class_name="NekoHoi4HudTasks")
        self.tasks = tasks_mod.TaskRegistry(data_dir, log=self._log,
                                            on_change=self.refresh_tasks, nudge=self.nudge)
        self._lock_key = lock_key
        self._tasks_key = tasks_key
        self._ticker: threading.Thread | None = None
        self._stop = threading.Event()
        self._chain = ""            # 用户亲口下的命令算一条链；叫她之后她下的命令算同一条链
        self._chain_at = 0.0
        self._ours_id = 0
        self._ours_at = 0.0

    # ── 生命周期 ────────────────────────────────

    def start(self) -> None:
        if not self.chat.start():
            self._log("命令窗没起来，任务清单照样跑（只是看不见）")
            return
        self.win.start()
        self.chat.add_line("muted", "按住 F7 说话；F11 锁定/解锁，F9 开关任务窗")
        self.refresh_tasks()
        self.chat.add_hotkey(self._lock_key, self._toggle_lock)
        self.chat.add_hotkey(self._tasks_key, self._toggle_tasks)
        self._stop.clear()
        self._ticker = threading.Thread(target=self._run_ticker, daemon=True, name="hoi4-tasks")
        self._ticker.start()

    def stop(self) -> None:
        self._stop.set()
        self.chat.stop()
        self.win.stop()

    # ── 登记 ────────────────────────────────────

    def new_chain(self) -> None:
        """用户亲口下了一道命令：开一条新的「叫她」链。"""
        self._chain = self.tasks.new_chain()
        self._chain_at = time.time()

    def register(self, kind: str, title: str, targets=None, meta: dict | None = None,
                 detail: str = "", notify: bool | None = None) -> None:
        chain = self._chain if (self._chain and time.time() - self._chain_at < 6 * 3600) else ""
        self.tasks.begin(kind, title, detail=detail, targets=targets, meta=meta,
                         notify=notify, chain=chain)
        self.chat.add_line("task", f"{tasks_mod.KIND_CN.get(kind, kind)}：{title}")

    def mark(self, title: str, note: str = "", status: str = "done") -> None:
        """已经办完的事（画线、接管……）：只留档。"""
        self.tasks.begin("other", title, detail=note, notify=False)
        self.tasks.rows(1)

    # ── 按住说话的一轮 ──────────────────────────

    def on_turn(self, kind: str, text: str, reply: str, err: str) -> None:
        if text:
            self.chat.add_line("me", text)
        if reply:
            self.chat.add_line("her" if kind != "order" else "task", reply)
        elif err:
            self.chat.add_line("warn", err)
        # 用户亲口说了话 = 新的一条链
        if text:
            self.new_chain()

    def sys(self, text: str) -> None:
        self.chat.add_line("sys", text)

    # ── 窗口控制 ────────────────────────────────

    def _toggle_lock(self) -> None:
        locked = self.chat.toggle_lock()
        self.win.set_locked(locked)

    def _toggle_tasks(self) -> None:
        self.win.toggle_visible()

    def set_locked(self, locked: bool) -> None:
        self.chat.set_locked(locked)
        self.win.set_locked(locked)

    def set_tasks_visible(self, visible: bool) -> None:
        if visible:
            self.win.show()
        else:
            self.win.hide()

    def refresh_tasks(self) -> None:
        rows = self.tasks.rows(10)
        lines = []
        for r in rows:
            mark = {"running": "▶", "done": "✓", "failed": "✗", "stopped": "■"}.get(r["status"], "·")
            prog = f" {r['progress']}/{r['total']}" if r["total"] > 1 else ""
            note = f" · {r['note']}" if r.get("note") else ""
            lines.append(("task" if r["status"] == "running" else "muted",
                          f"{mark} {r['kind_cn']} {r['title']}{prog}{note}"))
        if not lines:
            lines = [("muted", "还没有任务")]
        s = self.tasks.summary()
        self.win.set_lines(lines, status=f"执行中 {s['running']} · 完成 {s['done']}" +
                           (f" · 失败 {s['failed']}" if s["failed"] else ""))

    # ── 每 10 秒核对 ────────────────────────────

    def _run_ticker(self) -> None:
        while not self._stop.wait(10.0):
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 盯任务的线程不能死
                self._log(f"任务核对出错：{type(exc).__name__}: {exc}")

    def _ours(self) -> int:
        """玩家国家序号（缓存 5 分钟）。"""
        if self._ours_id and time.time() - self._ours_at < 300:
            return self._ours_id
        live = self._p._live()
        hint = self._p._player_hint()
        want = hint.get("name") or hint.get("tag") or ""
        loc = live.locate_named(want) if want else None
        addr = ((loc.get("addr") if isinstance(loc, dict) else loc) or 0) if loc else 0
        if not addr:
            return 0
        ag = live.connect()
        try:
            self._ours_id = int(ag.d(addr + 0x18))
            self._ours_at = time.time()
        finally:
            ag.close()
        return self._ours_id

    def tick(self) -> None:
        if not self.tasks.rows(50, status="running"):
            return
        live = self._p._live()
        cm = live.control_map(peek_only=True, max_stale=900.0) or {}
        prov_ctrl = {int(k): int(v) for k, v in (cm.get("prov_ctrl") or {}).items()}
        ours = self._ours()
        need_units = any(t["kind"] == "move" for t in self.tasks.rows(50, status="running"))
        prov_units: dict[int, int] = {}
        if need_units and ours:
            try:
                rd = getattr(live, "reader", None)
                ubp = (rd.units_by_prov() if rd is not None and rd.enabled() else None)
                if ubp is None:
                    # DLL 那边的键是国家地址
                    ubp = live.units_by_prov(peek_only=True) or {}
                    for prov, sides in ubp.items():
                        n = sum(int(c) for a, c in (sides or {}).items()
                                if self._addr_country(a) == ours)
                        if n:
                            prov_units[int(prov)] = n
                else:
                    # reader 快照的键是国家序号
                    for prov, sides in ubp.items():
                        n = sum(int(c) for cid, c in (sides or {}).items() if int(cid) == ours)
                        if n:
                            prov_units[int(prov)] = n
            except Exception as exc:  # noqa: BLE001
                self._log(f"读驻地分布失败：{type(exc).__name__}: {exc}")
        self.tasks.tick(prov_ctrl or None, ours, prov_units)

    def _addr_country(self, addr: int) -> int:
        try:
            ag = self._p._live().connect()
            try:
                return int(ag.d(int(addr) + 0x18))
            finally:
                ag.close()
        except Exception:  # noqa: BLE001
            return -1

    # ── 叫她 ────────────────────────────────────

    def nudge(self, t: tasks_mod.Task) -> bool:
        """任务完成 → 送一条参谋部通报进对话（宿主跑完整一轮，她可以接着下命令）。"""
        kind_cn = tasks_mod.KIND_CN.get(t.kind, t.kind)
        note = t.note or "完成了"
        text = (f"【参谋部通报·不是玩家】{kind_cn}「{t.title}」{note}。"
                f"请看一眼前线（hoi4_take_command action=status / hoi4_frontline），"
                f"决定是继续推进还是调整：继续就用 hoi4_take_command 的 attack（全线压上）"
                f"或 advance（推一格），要调整就说你的判断。只说要做的事，不用客套。")
        route = self._p._ensure_route()
        was_active = bool(route.status().get("route_active"))
        if not route.start():
            self.sys(f"想叫她，但游戏路由没接上：{route.status().get('route_error')}")
            return False
        try:
            route.push(text)
        finally:
            if not was_active:
                try:
                    route.end()
                except Exception:  # noqa: BLE001
                    pass
        self.sys(f"叫她了：{kind_cn}「{t.title}」{note}")
        return True

    # ── 状态 ────────────────────────────────────

    def status(self) -> dict:
        return {"chat": self.chat.status(), "tasks_win": self.win.status(),
                "tasks": self.tasks.summary(),
                "lock_key": self._lock_key, "tasks_key": self._tasks_key}

"""她的任务清单（0.17.0）：每道会动部队的命令登记一条任务，后台核对完成情况，完成后叫她。

为什么要有它（用户 12-05 晚的要求）：打游戏时命令她进攻，部队压上一格之后就不动了——
下一句要等用户再开口。现在每道命令都是一条任务：执行中 / 完成 / 失败，任务窗口里看得见；
任务完成时插件主动「叫」她一下（把一条参谋部通报送进对话，宿主会跑完整的一轮，
她可以接着下命令或者调整）。叫的次数有上限、有间隔，不会自己转个不停。

任务 kinds：
  attack     全线进攻（take_command action=attack）：targets = 压上去的那些省号；全部归我方 = 完成
  advance    推一格：targets = [目标省]；目标省归我方 = 完成
  offensive  进攻线（哨兵一格一格往下走）：targets = 线上待取的省；完成标志由命令自己报
  move       调兵（hoi4_move_units）：targets = [(省号, 师数)]；目的地我方驻军 ≥ 师数 = 完成
  other      其它（画线、接管……）：登记即完成，只留档
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

STATUS_CN = {"running": "执行中", "done": "完成", "failed": "失败", "stopped": "已停"}
KIND_CN = {"attack": "全线进攻", "advance": "推一格", "offensive": "进攻线",
           "move": "调兵", "other": "命令"}


class Task:
    __slots__ = ("id", "kind", "title", "detail", "targets", "meta", "notify",
                 "status", "created", "updated", "done_at", "total", "progress",
                 "note", "nudges", "last_nudge", "chain")

    def __init__(self, kind: str, title: str, detail: str = "", targets=None,
                 meta: dict | None = None, notify: bool = True, chain: str = "") -> None:
        self.id = uuid.uuid4().hex[:8]
        self.kind = kind
        self.title = title
        self.detail = detail or ""
        self.targets = list(targets or [])
        self.meta = dict(meta or {})
        self.notify = bool(notify)
        self.status = "running"
        self.created = time.time()
        self.updated = self.created
        self.done_at = 0.0
        self.total = max(1, len(self.targets))
        self.progress = 0
        self.note = ""
        self.nudges = 0
        self.last_nudge = 0.0
        self.chain = chain  # 同一条「叫她」链上的任务共用一个 id，用来数叫了几次

    def to_dict(self) -> dict:
        return {
            "id": self.id, "kind": self.kind, "kind_cn": KIND_CN.get(self.kind, self.kind),
            "title": self.title, "detail": self.detail,
            "status": self.status, "status_cn": STATUS_CN.get(self.status, self.status),
            "progress": self.progress, "total": self.total,
            "note": self.note, "nudges": self.nudges,
            "created": int(self.created), "updated": int(self.updated),
            "elapsed": int(time.time() - self.created),
            "targets": self.targets[:40], "meta": self.meta,
        }


class TaskRegistry:
    """线程安全。`tick(prov_ctrl, ours_id, prov_units)` 每 10 秒左右调一次。"""

    def __init__(self, data_dir: Path, log=None, on_change=None, nudge=None,
                 max_chain_nudges: int = 6, nudge_gap: float = 75.0, ttl: float = 1800.0) -> None:
        self._dir = Path(data_dir)
        self._log = log or (lambda msg: None)
        self._on_change = on_change
        self._nudge = nudge            # callable(task) -> bool  叫到了没有
        self._max_chain = max_chain_nudges
        self._gap = nudge_gap
        self._ttl = ttl
        self._lock = threading.Lock()
        self._tasks: list[Task] = []
        self._chain_nudges: dict[str, int] = {}
        self._last_any_nudge = 0.0
        self._load()

    # ── 存档 ────────────────────────────────────

    def _path(self) -> Path:
        return self._dir / "tasks.json"

    def _load(self) -> None:
        try:
            raw = json.loads(self._path().read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 没有就读不到
            return
        for row in raw.get("tasks") or []:
            try:
                t = Task(row.get("kind") or "other", row.get("title") or "",
                         row.get("detail") or "", row.get("targets") or [],
                         row.get("meta") or {}, bool(row.get("notify", True)),
                         row.get("chain") or "")
                t.id = row.get("id") or t.id
                t.status = row.get("status") or "stopped"
                t.created = float(row.get("created") or time.time())
                t.updated = float(row.get("updated") or t.created)
                t.done_at = float(row.get("done_at") or 0)
                t.progress = int(row.get("progress") or 0)
                t.note = row.get("note") or ""
                t.nudges = int(row.get("nudges") or 0)
                if t.status == "running":      # 插件重载时还在跑的：接着盯
                    t.status = "running"
                self._tasks.append(t)
            except Exception:  # noqa: BLE001 坏行丢掉
                continue
        self._chain_nudges = dict(raw.get("chain_nudges") or {})

    def _save(self) -> None:
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            rows = [t.to_dict() for t in self._tasks[-200:]]
            for t, row in zip(self._tasks[-200:], rows):
                row["chain"] = t.chain
                row["done_at"] = t.done_at
            tmp = self._path().with_suffix(".tmp")
            tmp.write_text(json.dumps({"tasks": rows, "chain_nudges": self._chain_nudges},
                                      ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path())
        except Exception as exc:  # noqa: BLE001 存不下不影响运行
            self._log(f"任务清单存盘失败：{type(exc).__name__}: {exc}")

    def _changed(self) -> None:
        self._save()
        cb = self._on_change
        if cb:
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass

    # ── 登记 ────────────────────────────────────

    def begin(self, kind: str, title: str, detail: str = "", targets=None,
              meta: dict | None = None, notify: bool | None = None,
              chain: str = "") -> Task:
        if notify is None:
            notify = kind in ("attack", "advance", "offensive", "move")
        t = Task(kind, title, detail, targets, meta, notify, chain)
        with self._lock:
            self._tasks.append(t)
            if len(self._tasks) > 300:
                self._tasks = self._tasks[-200:]
        if kind == "other":
            self.finish(t.id, "done", note="命令已执行")
        else:
            self._changed()
        self._log(f"任务登记：{KIND_CN.get(kind, kind)} {title}（{t.total} 项）")
        return t

    def update(self, task_id: str, progress: int | None = None, note: str = "",
               status: str | None = None) -> None:
        with self._lock:
            t = next((x for x in self._tasks if x.id == task_id), None)
            if t is None:
                return
            if progress is not None and progress != t.progress:
                t.progress = max(0, min(int(progress), t.total))
                t.updated = time.time()
            if note:
                t.note = note
                t.updated = time.time()
            if status and status != t.status:
                t.status = status
                t.done_at = time.time() if status != "running" else 0.0
                t.updated = time.time()
        self._changed()

    def finish(self, task_id: str, status: str, note: str = "") -> None:
        with self._lock:
            t = next((x for x in self._tasks if x.id == task_id), None)
            if t is None or t.status != "running":
                return
            t.status = status
            t.done_at = time.time()
            t.updated = t.done_at
            if note:
                t.note = note
            if status == "done":
                t.progress = t.total
            should = bool(t.notify and status == "done" and self._nudge)
        self._changed()
        if should:
            self._call_her(t)

    # ── 核对 ────────────────────────────────────

    def tick(self, prov_ctrl: dict | None, ours_id: int, prov_units: dict | None = None) -> None:
        """每 10 秒一次：看执行中的任务到哪了。`prov_ctrl` 为 None = 版图还没好，这轮不判。"""
        with self._lock:
            running = [t for t in self._tasks if t.status == "running"]
        if not running:
            return
        now = time.time()
        ctrl = prov_ctrl or {}
        units = prov_units or {}
        for t in running:
            if now - t.created > self._ttl:
                self.update(t.id, status="stopped", note="超时，不再盯")
                continue
            if t.kind in ("attack", "advance", "offensive"):
                if not ctrl or not ours_id:
                    continue
                if t.kind == "offensive" and t.meta.get("done_flag"):
                    self.finish(t.id, "done", note=t.note or "线推完了")
                    continue
                done = [p for p in t.targets if int(ctrl.get(int(p), 0) or 0) == int(ours_id)]
                prog = len(done)
                left = len(t.targets) - prog
                note = (f"{prog}/{len(t.targets)} 省已归我方" + (f"，还剩 {left} 个" if left else ""))
                if prog != t.progress or (note != t.note and prog):
                    self.update(t.id, progress=prog, note=note)
                if t.targets and prog >= len(t.targets):
                    self.finish(t.id, "done", note="目标省全部归我方")
            elif t.kind == "move":
                need = t.meta.get("count") or 0
                to = t.meta.get("to") or 0
                have = int(units.get(int(to), 0) or 0) if to else 0
                if need and have >= need:
                    self.finish(t.id, "done", note=f"{have} 个师已到目的地")
                elif t.progress != (1 if have else 0):
                    self.update(t.id, progress=1 if have else 0,
                                note=f"目的地现在 {have} 个师（要 {need} 个）")

    # ── 叫她 ────────────────────────────────────

    def _call_her(self, t: Task) -> None:
        """任务完成 → 叫她。同一条链最多 N 次，两次之间至少 _gap 秒。"""
        now = time.time()
        chain = t.chain or t.id
        with self._lock:
            n = self._chain_nudges.get(chain, 0)
            if n >= self._max_chain:
                self._log(f"任务 {t.title} 完成了，但这条链已经叫过 {n} 次，不再叫")
                return
            if now - self._last_any_nudge < self._gap:
                self._log(f"任务 {t.title} 完成了，刚叫过（{now - self._last_any_nudge:.0f} 秒前），这次不叫")
                return
            self._chain_nudges[chain] = n + 1
            self._last_any_nudge = now
            t.nudges += 1
            t.last_nudge = now
        self._save()
        try:
            ok = bool(self._nudge(t))
        except Exception as exc:  # noqa: BLE001
            ok = False
            self._log(f"叫她失败：{type(exc).__name__}: {exc}")
        self._log(f"任务完成 → 叫她（第 {n + 1} 次，链 {chain}）：{'成功' if ok else '没送进去'}｜{t.title}")

    # ── 查 ──────────────────────────────────────

    def rows(self, limit: int = 20, status: str | None = None) -> list[dict]:
        with self._lock:
            items = [t.to_dict() for t in reversed(self._tasks) if not status or t.status == status]
        return items[:limit]

    def summary(self) -> dict:
        with self._lock:
            running = sum(1 for t in self._tasks if t.status == "running")
            done = sum(1 for t in self._tasks if t.status == "done")
            failed = sum(1 for t in self._tasks if t.status in ("failed", "stopped"))
        return {"running": running, "done": done, "failed": failed, "total": len(self._tasks)}

    def new_chain(self) -> str:
        """用户下一次亲口下命令时开一条新链（叫她的次数重新计）。"""
        return uuid.uuid4().hex[:8]

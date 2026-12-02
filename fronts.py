# -*- coding: utf-8 -*-
"""前线工具（0.14.0）：把「包围」拆成游戏里的**一条条前线**。

游戏机制（HOI4 Wiki：Battle plan）：前线只能画在边界上，一条前线是一段
**连续**的国境线；互不相连的边界（比如被波兰隔开的本土和东普鲁士）必须
各画一条，几条前线之间分兵。德国-波兰因此最多两条互不重复的前线——
这不是我们的切法，是拓扑决定的。

这里三件事：
- `split_fronts`：纯函数，把「我方一侧的边境位置」按连通性切成若干段；
- `plan`：某国边境分几条、每条多少省、缺多少师、**最近的兵在几跳外**；
- `draw`：把 N 个师派到某条前线（或全部），线上已有的师不动，其余就近填补。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .command import CommandError

_PORTS: dict[int, int] | None = None


def ports() -> dict[int, int]:
    """省号 → 港口等级（从游戏 history/states 的 naval_base 解析，离线生成）。"""
    global _PORTS
    if _PORTS is None:
        try:
            raw = json.loads((Path(__file__).parent / "data" / "ports.json")
                             .read_text(encoding="utf-8"))
            _PORTS = {int(k): int(v) for k, v in (raw.get("ports") or {}).items()}
        except Exception:  # noqa: BLE001 没有清单就退化成"海运不可用"
            _PORTS = {}
    return _PORTS

INF = 1 << 30

__all__ = ["split_fronts", "plan", "draw"]


def split_fronts(positions: dict, adj: dict) -> list[list[int]]:
    """位置表 → 若干条连续前线（每条 = 一个连通分量，按省号排序）。

    只在**位置之间**判断相邻：中间隔着不挨目标国的我省，就是边境断开，
    游戏里也得另画一条。飞地天然自成一段。
    """
    seen: set[int] = set()
    out: list[list[int]] = []
    for p in sorted(positions):
        if p in seen:
            continue
        comp, stack = [], [p]
        seen.add(p)
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nb in adj.get(cur, ()) or ():
                nb = int(nb)
                if nb in positions and nb not in seen:
                    seen.add(nb)
                    stack.append(nb)
        out.append(sorted(comp))
    return out


def _reach(cmd, start: int, gaps: set[int], adj: dict, ctrl: dict,
           pass_cids: set[int]) -> tuple[int | None, int]:
    """最近的缺口：陆路 BFS 优先；陆路不通时，两端都沿海按海运可达（hops=-2）。

    游戏里跨海战略调动是合法动作（0.14.0 真机：单格直令到柯尼斯堡，
    引擎接令）。所以「陆地走不到」不等于「够不着」——只要起点和某个
    缺口都沿海，就允许派，具体装哪条船交给引擎。
    """
    g, d = cmd._nearest_gap(start, gaps, adj, ctrl, pass_cids)
    if g is not None:
        return g, d
    # 内陆师也能走：沿我方/友邦领土走到**任意沿海省（港口）**，再海运到
    # 沿海缺口。所以判据不是"出发省沿海"，而是"出发省能不能走到港口"。
    # 邻接里有不属于任何国家的省 = 海；控制图只用手里这份（peek 在工具
    # 上下文里会被让位机制挡住）。
    if not ctrl:
        return None, -1

    def coastal(x: int) -> bool:
        return any(int(n) not in ctrl for n in (adj.get(int(x)) or ()))

    ps = ports()
    if not ps:
        return None, -1

    def bfs_port(src: int) -> int:
        """从 src 沿我方/友邦地盘走，最近的港口几跳；走不到返回 -1。"""
        seen, fr, d = {src}, [src], 0
        while fr and d <= 40:
            for q in fr:
                if q in ps:
                    return d
            nxt = []
            for q in fr:
                for nb in adj.get(q) or ():
                    nb = int(nb)
                    if nb in seen or ctrl.get(nb, -1) not in pass_cids:
                        continue
                    seen.add(nb)
                    nxt.append(nb)
            fr, d = nxt, d + 1
        return -1

    h1 = bfs_port(start)
    if h1 < 0:
        return None, -1
    # 上船港 → 海运 → 下船港（缺口或缺口附近）→ 陆路到缺口
    for q in sorted(gaps):
        h2 = bfs_port(q)
        if h2 >= 0:
            return q, -(h1 + h2 + 2)
    return None, -1



def _hungarian(cost):
    """最小总成本的矩形指派（n 行=师，m 列=缺口；INF=不可达）。

    为什么必须是全局最优：逐师找"最近的缺口"会互相抢位，最后可能
    柏林师去南方、南方师来柏林，总行军时间反而更长（用户当场指出）。
    这里用匈牙利算法一次算完整张代价表的最优配对。
    """
    n = len(cost)
    m = len(cost[0]) if n else 0
    if not n or not m:
        return []
    transposed = n > m
    if transposed:
        cost = [list(col) for col in zip(*cost)]
        n, m = m, n
    u = [0] * (n + 1)
    v = [0] * (m + 1)
    p = [0] * (m + 1)
    way = [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [INF] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = INF
            j1 = 0
            for j in range(1, m + 1):
                if used[j]:
                    continue
                cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                if cur < minv[j]:
                    minv[j] = cur
                    way[j] = j0
                if minv[j] < delta:
                    delta = minv[j]
                    j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    out = []
    for j in range(1, m + 1):
        if p[j]:
            i, jj = p[j] - 1, j - 1
            out.append((jj, i) if transposed else (i, jj))
    return out


def _dist_map(start: int, gaps: set[int], adj: dict, ctrl: dict,
              pass_cids: set[int], cap: int = 64) -> dict[int, int]:
    """一次 BFS：start 到每个缺口的陆路跳数（走不到的不在字典里）。"""
    dist = {int(start): 0}
    frontier = [int(start)]
    d = 0
    left = set(int(g) for g in gaps)
    out: dict[int, int] = {}
    if int(start) in left:
        out[int(start)] = 0
    while frontier and d < cap and len(out) < len(left):
        d += 1
        nxt = []
        for p in frontier:
            for nb in adj.get(p) or ():
                nb = int(nb)
                if nb in dist:
                    continue
                if ctrl.get(nb, -1) not in pass_cids and nb not in left:
                    continue
                dist[nb] = d
                if nb in left:
                    out[nb] = d
                nxt.append(nb)
        frontier = nxt
    return out


def _units_by_prov(cmd, player_addr, player_short=""):
    obs = cmd.observe(player_addr, player_short)
    by: dict[int, int] = {}
    for u in obs["units"]:
        by[int(u["prov"])] = by.get(int(u["prov"]), 0) + 1
    return obs, by


def plan(cmd, player_addr, target: str, provinces=None) -> dict:
    """某国与我国控制区之间有几条前线、每条多少省、缺多少师、最近的可派师。"""
    em = cmd._live.encircle_map(player_addr, target)
    br = em["br"]
    if br.get("pending"):
        return {"ok": False, "pending": True,
                "note": br.get("note") or "版图正在扫。"}
    if not br.get("ok"):
        return {"ok": False, "note": br.get("note") or "查不到这个国家。"}
    positions = dict(em.get("positions") or {})
    if not br.get("rows") or not positions:
        return {"ok": False, "note": br.get("note") or "跟我们不接壤。"}
    if provinces:
        want = {int(p) for p in provinces}
        positions = {p: e for p, e in positions.items() if p in want}
        if not positions:
            return {"ok": False, "note": "点名的那些省不在边境线上。"}
    adj, ctrl = em["adj"] or {}, em["ctrl"] or {}
    pass_cids = em["pass_cids"] or set()
    obs, by = _units_by_prov(cmd, player_addr)
    # 占位 = 我方**任何**师站着（含别的集团军）；by 只统计接管表里的师
    up = em.get("up") or {}
    up_short = em.get("up_short") or {}
    mine_names = set()
    try:
        mine_names |= set(cmd._live._friendly_names() or ())
    except Exception:  # noqa: BLE001
        pass

    def held(p: int) -> bool:
        if int((up.get(int(p)) or {}).get(int(player_addr), 0)) > 0:
            return True
        return any(up_short.get(int(a)) in mine_names
                   for a in (up.get(int(p)) or {}))

    fronts = []
    for i, comp in enumerate(groups):
        hot = sum(1 for p in comp if positions[p].get("hot"))
        ours = sum(1 for p in comp if held(p))
        mine_tbl = sum(by.get(p, 0) for p in comp)
        gaps = [p for p in comp if not held(p)]
        d, fromp = nearest.get(i, (-1, 0))
        fronts.append({"idx": i + 1, "provs": comp, "size": len(comp),
                       "hot": hot, "ours": ours, "mine_tbl": mine_tbl,
                       "gaps": gaps,
                       "need": len(comp), "short": max(0, len(comp) - ours),
                       "nearest_hops": d, "nearest_from": fromp})
    return {"ok": True, "target": br.get("target"),
            "positions": len(em["positions"]), "fronts": fronts,
            "units": len(obs["units"]), "em": em}


def draw(cmd, player_addr, target: str, front=0, units_limit: int = 0,
         player_short: str = "", dry_run: bool = False) -> dict:
    """把师派到第 `front` 条前线（0 = 全部）。规则见模块说明。"""
    em = cmd._live.encircle_map(player_addr, target)
    br = em["br"]
    if br.get("pending"):
        raise CommandError("map_pending", br.get("note") or "版图正在扫。",
                           "十几秒后再说一次。")
    if not br.get("ok") or not br.get("rows") or not em.get("positions"):
        raise CommandError("no_border",
                           br.get("note") or "跟我们不接壤，围不了。",
                           "先查接壤国名单。")
    positions = dict(em["positions"])
    adj, ctrl = em["adj"] or {}, em["ctrl"] or {}
    pass_cids = em["pass_cids"] or set()
    groups = split_fronts(positions, adj)
    if front:
        try:
            front = int(front)
        except (TypeError, ValueError):
            raise CommandError("bad_input", f"第几条前线？「{front}」认不出。",
                               "先用 frontplan 看有几条线。")
        if not 1 <= front <= len(groups):
            raise CommandError("bad_front",
                               f"这里只有 {len(groups)} 条前线，没有第 {front} 条。",
                               "先用 frontplan 看编号。")
        sel = [groups[front - 1]]
    else:
        sel = groups
    sel_provs = {p for comp in sel for p in comp}
    obs = cmd.observe(player_addr, player_short)
    units = list(obs["units"])
    army = obs["state"].get("army")
    up = em.get("up") or {}
    up_short = em.get("up_short") or {}
    mine_names = {"德国"} | set()      # 占位=我方或盟友/仆从的部队
    try:
        mine_names |= set(cmd._live._friendly_names() or ())
    except Exception:  # noqa: BLE001
        pass

    def held(p: int) -> bool:
        for a, n in (up.get(int(p)) or {}).items():
            if int(a) == int(player_addr) or int(n) > 0:
                if int(a) == int(player_addr):
                    return True
                nm = up_short.get(int(a))
                if nm and nm in mine_names:
                    return True
        return int((up.get(int(p)) or {}).get(int(player_addr), 0)) > 0

    garrison = [u for u in units if int(u["prov"]) in sel_provs]
    covered = {p for p in sel_provs if held(p)}
    gaps = {p for p in sel_provs if not held(p)}
    hot = {p for p in sel_provs if positions[p].get("hot")}
    free = [u for u in units if int(u["prov"]) not in sel_provs]
    if units_limit:
        free = free[:max(0, int(units_limit))]

    assign: dict[int, list[dict]] = {}
    used_uids: set[int] = set()
    unreachable: list[int] = []
    filled: set[int] = set()
    # 全局最优：一次算出"师×缺口"整张距离表，匈牙利算法求最小总跳数。
    # 陆路走不到的用海运估算（到港 + 上岸），仍不可达 = INF（不派）。
    glist = sorted(gaps)
    if glist and free:
        dmaps = [_dist_map(int(u["prov"]), gaps, adj, ctrl, pass_cids)
                 for u in free]
        cost = []
        for u, dm in zip(free, dmaps):
            row = []
            for g in glist:
                if g in dm:
                    row.append(dm[g])
                else:
                    gg, dd = _reach(cmd, int(u["prov"]), {g}, adj, ctrl,
                                    pass_cids)
                    row.append(-dd + 100 if (gg is not None and dd <= -2)
                               else INF)
            cost.append(row)
        for i, j in _hungarian(cost):
            if cost[i][j] >= INF:
                continue
            u = free[i]
            g = glist[j]
            assign.setdefault(g, []).append(u)
            filled.add(g)
            used_uids.add(int(u["uid"]))
        # 没被选中的师：如果它对任何缺口都不可达，才算"够不着"；
        # 其余是"没轮到"（缺口已经占满），留在原地待命，不是够不着。
        free = [u for u in free if int(u["uid"]) not in used_uids]
        for i, u in enumerate(free):
            if i < len(cost) and all(c >= INF for c in cost[i]):
                unreachable.append(int(u["prov"]))
        unreachable = sorted(set(unreachable))
    uncovered = sorted(gaps - filled)
    # 富余师：就近加倍到热点（一省至多 +2），再富余原地
    extra: dict[int, int] = {}
    for u in list(free):
        want = {p for p in hot if extra.get(p, 0) < 2}
        if not want:
            break
        g, _d = _reach(cmd, int(u["prov"]), want, adj, ctrl, pass_cids)
        if g is None:
            unreachable.append(int(u["prov"]))
            continue
        extra[g] = extra.get(g, 0) + 1
        assign.setdefault(g, []).append(u)
        used_uids.add(int(u["uid"]))
        free.remove(u)
    rows = [{"dst": int(dst), "addrs": [u["addr"] for u in us],
             "origin": {int(u["addr"]): int(u["prov"]) for u in us}}
            for dst, us in assign.items()]
    out = {"active": True, "army": army, "target": br.get("target"),
           "front": front or 0, "front_count": len(groups),
           "front_size": len(sel_provs), "covered": len(covered),
           "covered_other": len(covered) - len({int(u["prov"]) for u in garrison}),
           "garrison": len(garrison), "sent": sum(len(r["addrs"]) for r in rows),
           "uncovered": uncovered, "unreachable": sorted(set(unreachable)),
           "stayed": len(free), "rows": rows, "moved": 0,
           "dry_run": bool(dry_run)}
    if not rows:
        out["note"] = "这条线上都已经有人，或者手上没有能动的师。"
        return out
    if dry_run:
        out["note"] = (f"试运行：第 {front or '全部'} 条线 {len(sel_provs)} 省，"
                       f"派 {out['sent']} 个师，缺 {len(uncovered)} 处。")
        return out
    import time as _t
    r = cmd._apply(player_addr, rows, "画前线", deadline=_t.time() + 18.0)
    out.update({"moved": r["done"], "failed": r["failed"], "note": r["note"],
                "deferred": r.get("deferred", 0),
                "dst_owner": r.get("dst_owner") or {},
                "dst_ours": r.get("dst_ours") or {}})
    if r.get("reasons"):
        out["reasons"] = r["reasons"]
    carrying = 0
    try:
        _t.sleep(0.6)
        for u in cmd._live.units_by_id(player_addr, sorted(used_uids)):
            if int(u.get("order") or 0) or (u.get("path") or []):
                carrying += 1
    except Exception as exc:  # noqa: BLE001
        cmd._log(f"前线回读失败：{type(exc).__name__}: {exc}")
        out["verified"] = False
    out["carrying"] = carrying
    out.setdefault("verified", True)
    # 登记"跟随"：哨兵每轮按这条记录重算前线、补空位（0.14.3）。
    # 用户说「包围」/「画这条线」之后不需要再喊一遍，战线推上去后
    # 后方师会自动跟上；说「停止跟随」才停。
    try:
        st = cmd._read_state() or {}
        plan = st.get("plan") or {}
        plan["follow"] = {"target": str(br.get("target") or target),
                          "front": int(front or 0), "at": time.time()}
        st["plan"] = plan
        cmd._write_state(st)
    except Exception as exc:  # noqa: BLE001 登记失败不影响这次下令
        cmd._log(f"登记前线跟随失败：{type(exc).__name__}: {exc}")
    return out

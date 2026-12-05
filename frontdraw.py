"""引擎原生画线：把 p299 探针实弹打通的画线序列接进插件。

路线出处（全部真机验证过，详见 HOI4_外部画线实操路线图.md §9-13）：

- handle 解析器 ``0x1eae180``：传「指向 8 字节 handle 的指针」，
  低 dword = type、高 dword = id，返回对象指针。
  实测 type：命令组 COrdersGroup = 53、前线 CFront = 66；
  段 CFrontSection 不进全局 handle 表，只能从前线对象 +0x60 数组里拿。
- 命令构造 ``0x15ced70``（COrderNewRootCommand ctor）：
  ``RootCtor(cmd, group, section, 0, 0x3e8, arg6)``；arg6 是
  ``{元素指针, +0xc 数量}`` 包装，数量 = 0 时构造函数直接跳过、不碰指针，
  传 16 字节零块即可（p280/p283 两次崩溃的根因就是把它当裸结构/回放旧指针）。
- 入队 ``0x1ee2250``（Post）：``Post(session, cmd, 0)``。p285 三点盯梢实证：
  注入命令与玩家真实命令被引擎各执行一次——引擎把外部命令当自己人的消费。
- 候选段是引擎每日/整点重算好的：``CFront+0x60 = CFrontSection* 数组``、
  ``+0x68 = 数量``；段预检 ``[sec+0x18] -> 所属 CFront* -> +0x10 低 dword == 66``。

为什么不走 battleplan.py 的 CFront 直改：那是**战区防守数据**（引擎自动分兵
的输入），不是玩家画的前线命令；直改容器是高风险的路线 D。这条路线全程只调
引擎函数、不手写任何游戏结构 —— 用户 2026-11-28 定的方向。

线程语义：p299 的 Frida 回调跑在游戏主线程上；DLL 的 CALL/CALL6 用窗口过程
钩子把调用投到同一条主线程，语义等价。CALL6 是 0.6.0 新增（RootCtor 在
rcx..r9 之外还要两个栈参，四参 CALL 装不下）。

所有地址来自 ``assets/live_symbols.json`` 的 ``draw`` 块，写操作走
LiveGame._guard_write 版本闸 —— 偏移绑 1.16.9，换版本作废。
"""

from __future__ import annotations

import json
import struct
import threading
import time
from pathlib import Path

from . import nekoagent

__all__ = ["DrawError", "EngineDraw", "handle_u64", "GROUP_TYPE", "FRONT_TYPE"]

GROUP_TYPE = 53   # COrdersGroup 的 handle type（p299 实测）
FRONT_TYPE = 66   # CFront 的 handle type（p299 实测）
# 句柄管理器表（0.16.10，12-05 反汇编 0x1eae180）：type<100 的句柄走
# `[0x322D510][type*8]` 指向的管理器；管理器 = 哈希表：+8 条目数组（0x18 字节/条：
# +4 状态字节、+8 type、+0xC id、+0x10 对象指针）、+0x14 掩码（桶数-1）、+0x18 最大探测长度。
# 一次整读就能枚举某类句柄的**全部**对象——scan_type 只扫 id 1..63，前线 id 实际到几百
# （12-05 真机订单实例引用 66:758），「全世界只有 63 条前线」就是它截出来的。
HANDLE_TABLE_PTR_RVA = 0x322D510
HANDLE_ENTRY_SIZE = 0x18
# COrderNewRootCommand ctor（0x15ced70）第 7 参落的字节：bool → 实例 +0x380。
# 12-04 反汇编实证：CALL6 只传 6 参，这一槽是栈残留（真机读到 0xe6），非零会让
# Execute 多做一次重算，画线结果随栈内容漂移。Post 前必须写 0（p354 真机：写 0 后
# 四军实例几何全部正确）。
OFF_CMD_FLAG = 0x68
ORDER_INSTANCE_VT = 0x26053D8   # COrderInstance vtable RVA（RTTI 实测）
INST_TYPE_FRONT = 2             # 实例类型 2 = 前线订单（0xc07830(group, 2)）
EP_IDS = frozenset((3384, 9346, 6375, 9327, 3380, 3351, 11386, 9372))          # 柯尼斯堡/埃姆兰-马祖伦
HOME_IDS = frozenset((11288, 9252, 11260, 9511, 3510, 6462, 3283, 11467, 479,
                      9457, 9470, 9387, 444, 11478, 6236, 6590, 3583, 11316, 11343))  # 波美拉尼亚/西里西亚/奥斯特马克/摩拉维亚

_MAX_HANDLE_ID = 0x40     # p299 scan 同款上界：两类对象的 id 都远小于这个
_MISS_CUTOFF = 12         # 连续解析不到就停，id 是稠密分配的，别白跑 64 轮

# 0.16.13：前线归属缓存改成**模块级**——每次工具调用都会 new 一个 EngineDraw，
# 实例级缓存等于每次都重扫 1642 条前线（12 秒）。按 (pid, base) 共享，并加锁：
# 后台线程在扫时工具线程等它扫完（DLL 命令本来也是串行的），不再各扫一遍。
_FRONT_OWNER_CACHE: dict[tuple, dict[int, int]] = {}
_FRONT_SCAN_LOCK = threading.Lock()
_OUR_FRONTS_CACHE: dict[tuple, tuple[float, list]] = {}


def _heap(x: int) -> bool:
    """看起来像用户态堆/映像指针。0x10000 ~ 0x7FFF_FFFF_FFFF。"""
    return 0x10000 < x < 0x7FFFFFFFFFFF


class DrawError(RuntimeError):
    """画线失败。code: no_idler / no_toolctx / no_session / agent_old /
    no_group / no_front / bad_section / ctor_verify / version / failed。"""

    def __init__(self, code: str, msg: str, hint: str = ""):
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.hint = hint


def handle_u64(htype: int, hid: int) -> int:
    """8 字节 handle 的内存形态：低 dword = type、高 dword = id（p299 同款）。"""
    return ((hid & 0xFFFFFFFF) << 32) | (htype & 0xFFFFFFFF)


def _cfg(sym: dict) -> dict:
    cfg = (sym or {}).get("draw") or {}
    if not cfg:
        raise DrawError("failed", "live_symbols.json 里没有 draw 地址块。",
                        "这份插件包可能太旧，重装插件。")
    return cfg


def _rva(cfg: dict, key: str) -> int:
    return int(cfg[key])


def _ver_at_least(ver: str, want: str) -> bool:
    try:
        got = tuple(int(x) for x in ver.split("."))
        ref = tuple(int(x) for x in want.split("."))
    except ValueError:
        return False
    while len(got) < len(ref):
        got = got + (0,)
    return got >= ref


class EngineDraw:
    """一条通往引擎画线管线的通道。持有一个 Agent 连接的会话缓存。

    用法（live 是 livegame.LiveGame）::

        d = EngineDraw(live)
        rows = d.fronts()          # 候选前线：66:id、每条多少段
        rows = d.groups()          # 命令组：53:id
        r = d.draw(gi=1, fi=1)     # 画线（idx 缺省=第一条合法段）
    """

    def __init__(self, live) -> None:
        self._live = live
        self._scratch: int = 0
        self._session_key: tuple[int, int] = (0, 0)
        self._agent_ok: bool = False

    # ── 资源 ──────────────────────────────────

    def _ag(self) -> nekoagent.Agent:
        ag = self._live.connect()
        key = (ag.pid, ag.base)
        if key != self._session_key:
            self._session_key = key
            self._scratch = 0
            self._agent_ok = False
        if not self._agent_ok:
            ver = nekoagent.probe_ver()
            if not _ver_at_least(ver.get("ver") or "", "0.6.0"):
                raise DrawError(
                    "agent_old",
                    f"游戏里跑的代理是 {ver.get('ver') or '更旧的版本'}，还没有"
                    "六参调用（CALL6），画线下不去。",
                    "让用户完全退出游戏再开一次——重开后插件会把新版代理注进去。",
                )
            self._agent_ok = True
        return ag

    def _cfg(self) -> dict:
        return _cfg(self._live._sym)

    def _scratch_of(self, ag: nekoagent.Agent, cfg: dict) -> int:
        """8 字节暂存块：放 handle 给解析器读。按 (pid, base) 失效。"""
        if not self._scratch:
            rva_new = int((self._live._build() or {}).get("rva_new") or 0)
            if not rva_new:
                raise DrawError("failed", "live_symbols.json 里没有分配函数地址。")
            scratch = ag.malloc(8, rva_new)
            if not _heap(scratch):
                raise DrawError("failed", "引擎没给出 handle 暂存内存。")
            self._scratch = scratch
        return self._scratch

    # ── 底层步骤 ──────────────────────────────

    def resolve(self, ag: nekoagent.Agent, cfg: dict, htype: int, hid: int) -> int:
        scratch = self._scratch_of(ag, cfg)
        ag.write(scratch, struct.pack("<Q", handle_u64(htype, hid)))
        ptr = ag.call(ag.base + _rva(cfg, "rva_resolve_handle"), scratch)
        return ptr if _heap(ptr) else 0

    def session_addr(self, ag: nekoagent.Agent, cfg: dict) -> int:
        """Post 的第一参：命令队列会话对象。

        0.14.5 改扫描法。真机踩案（2026-11-29 07:20）：旧派生链
        idler → +0x9e0 → +0x50 在前线工具未激活时拿回的是 CInGameIdler
        自己（派生对象虚表 == idler 虚表 0x25f1138 铁证），Post 全写进了
        idler 的内存——命令永远不被消费：CanExecute 手动调用能过（=1）、
        会话计数器 +0x758 恒 0（AI 每秒上百条命令，真会话该狂涨）。

        现在直接全内存扫「队列单例虚表」（0x27880c0，p299 实测），会话
        对象全游戏唯一；挑 +0x758 计数器最大的命中（活的执行会话）。
        """
        vt = ag.base + _rva(cfg, "queue_vt_rva")
        hits = [h for h in ag.scan_all(vt) if _heap(h)]
        if not hits:
            raise DrawError(
                "no_session",
                "全内存没扫到命令队列会话对象——游戏可能还在加载。",
                "等进地图后再试一次。",
            )
        best, best_ctr = hits[0], -1
        for h in hits:
            try:
                c = ag.d(h + 0x758)
            except Exception:  # noqa: BLE001 读不动就跳过这个候选
                continue
            if c > best_ctr:
                best, best_ctr = h, c
        return best

    # ── 枚举 ──────────────────────────────────

    def scan_type(self, ag: nekoagent.Agent, cfg: dict, htype: int) -> list[int]:
        """枚举某类 handle 的现存 id（返回 id 列表）。"""
        ids = self.handle_ids(ag, htype)
        if ids:
            return ids
        # 兜底：句柄表读不到（结构变了/假件）就按老办法逐个解析 id 1..63
        out: list[int] = []
        miss = 0
        for hid in range(1, _MAX_HANDLE_ID):
            if self.resolve(ag, cfg, htype, hid):
                out.append(hid)
                miss = 0
            else:
                miss += 1
                if miss >= _MISS_CUTOFF and out:
                    break
        return out

    # ── 句柄表直读（0.16.10）────────────────────────────────

    def handle_entries(self, ag: nekoagent.Agent, htype: int) -> list[dict]:
        """某类句柄的全部条目：[{id, obj}]，整读哈希表一次搞定；读不到返回 []。

        真机核对（12-05 p363，pid 5252）：表**内联**在 base+0x322D510（lea 取址后直接按
        type 索引，不是指针），66 类管理器 mask=0x7ff、maxprobe=13，条目 2061 个，
        其中有状态的 66 类条目 ≥1603——全世界前线一千多条，老办法只看到 63。
        """
        try:
            mgr = ag.q(ag.base + HANDLE_TABLE_PTR_RVA + htype * 8)
            if not _heap(mgr):
                return []
            entries = ag.q(mgr + 8)
            mask = ag.d(mgr + 0x14)
            maxprobe = ag.d(mgr + 0x18) & 0xFF
            if not _heap(entries) or mask <= 0 or mask > 0xFFFF:
                return []
            n = mask + 1 + maxprobe
            raw = ag.read(entries, HANDLE_ENTRY_SIZE * n)
            out: list[dict] = []
            for i in range(len(raw) // HANDLE_ENTRY_SIZE):
                base_i = i * HANDLE_ENTRY_SIZE
                state = raw[base_i + 4]
                typ, hid = struct.unpack_from("<II", raw, base_i + 8)
                obj = struct.unpack_from("<Q", raw, base_i + 0x10)[0]
                if state >= 1 and typ == htype and _heap(obj):
                    out.append({"id": hid, "obj": obj})
            out.sort(key=lambda e: e["id"])
            return out
        except Exception:  # noqa: BLE001 结构不符/读失败 → 调用方兜底
            return []

    def handle_ids(self, ag: nekoagent.Agent, htype: int) -> list[int]:
        return [e["id"] for e in self.handle_entries(ag, htype)]

    def fronts(self) -> list[dict]:
        """现役前线清单：66:id、段数（size）、第一条合法段的下标；含 ``obj``（对象指针，内部用）。

        0.16.10：先整读句柄表拿全部 66 类对象（id 可到几百），读不到再退回逐 id 解析。
        """
        ag = self._ag()
        cfg = self._cfg()
        rows: list[dict] = []
        ents = self.handle_entries(ag, FRONT_TYPE)
        cands: list[tuple[int, int]] = [(e["id"], e["obj"]) for e in ents]
        if not cands:
            cands = [(hid, self.resolve(ag, cfg, FRONT_TYPE, hid))
                     for hid in self.scan_type(ag, cfg, FRONT_TYPE)]
        for hid, front in cands:
            if not front or not _heap(front):
                continue
            try:
                arr = ag.q(front + _rva(cfg, "off_front_sections"))
                count = ag.d(front + _rva(cfg, "off_front_sec_count"))
            except Exception:  # noqa: BLE001
                arr, count = 0, 0
            if not _heap(arr):
                arr, count = 0, 0
            first_ok = -1
            for i in range(min(count, 512)):
                sec = ag.q(arr + i * 8)
                if not _heap(sec):
                    continue
                fobj = ag.q(sec + _rva(cfg, "off_section_front_ptr"))
                if _heap(fobj) and ag.d(fobj + _rva(cfg, "off_section_id")) == FRONT_TYPE:
                    first_ok = i
                    break
            rows.append({"id": hid, "handle": f"{FRONT_TYPE}:{hid}",
                         "sections": count, "first_ok": first_ok, "obj": front})
        rows.sort(key=lambda r: r["id"])
        return rows

    def groups(self) -> list[int]:
        """现役命令组清单（53:id）。哪个 id 对应哪个集团军，阶段 3 接。"""
        ag = self._ag()
        return self.scan_type(ag, self._cfg(), GROUP_TYPE)

    # ── 我方阵营前线（0.16.8/0.16.10/0.16.13）：游戏前线工具显示的那份段清单，只留我方阵营参与的 ──

    OFF_FRONT_SIDE_A = 0x28      # CFront+0x28 = 甲侧省份指针数组（+0x30 数量）；真机 400/400 首元素是 CProvince
    OFF_PROV_CONTROLLER = 0x160  # CProvince+0x160 控制国序号（与全服控制图同一字段）

    def front_owner(self, ag: nekoagent.Agent, front: int) -> int:
        """前线甲侧第一个省的控制国序号（3 条读）；读不到返回 0。

        12-05 真机（p368）：id 1–12 的前线首省控制者全是德国(1)，法国(2) 83 条、
        意大利(5) 81 条……分布就是各国自己的边境前线集合，正是游戏前线工具
        给选中集团军显示的那份清单。比「第一个段采样」少一半读，且不用控制图。
        """
        try:
            arr = ag.q(front + self.OFF_FRONT_SIDE_A)
            if not _heap(arr):
                return 0
            p0 = ag.q(arr)
            if not _heap(p0):
                return 0
            return ag.d(p0 + self.OFF_PROV_CONTROLLER)
        except Exception:  # noqa: BLE001
            return 0

    def side_front_scan(self, ag: nekoagent.Agent, owners: set[int],
                        progress: dict | None = None) -> dict:
        """扫一遍全世界前线的归属，只对**新出现**的句柄 id 读 3 条，结果按 (pid, base) 缓存。

        返回 {"fronts": [{id, front, owner}], "total": 活着的总数, "scanned": 已知归属数}；
        进度写进 ``progress``（调用方传进来的 dict，面板线程边扫边读）和
        ``self.front_scan_progress``：{"done", "total", "ours", "running"}。
        真机（12-05 p370）：1642 条冷扫 12.5 秒，热扫 0.02 秒。
        """
        prog = progress if progress is not None else {}
        prog.update({"done": 0, "total": 0, "ours": 0, "running": True})
        self.front_scan_progress = prog
        ents = self.handle_entries(ag, FRONT_TYPE)
        key = (ag.pid, ag.base)
        with _FRONT_SCAN_LOCK:            # 同一时刻只有一个扫描者；后来者等它扫完直接用缓存
            known: dict[int, int] = dict(_FRONT_OWNER_CACHE.get(key, {}))
            live = {e["id"]: e["obj"] for e in ents}
            todo = [i for i in live if i not in known]
            prog["total"] = len(todo)
            for k, i in enumerate(todo):
                known[i] = self.front_owner(ag, live[i])
                prog["done"] = k + 1
            known = {i: c for i, c in known.items() if i in live}
            _FRONT_OWNER_CACHE[key] = known
        fronts = [{"id": i, "front": live[i], "owner": c}
                  for i, c in known.items() if c in owners]
        fronts.sort(key=lambda r: r["id"])
        prog.update({"ours": len(fronts), "running": False})
        return {"fronts": fronts, "total": len(live), "scanned": len(known),
                "progress": dict(prog)}

    def our_fronts(self, ag: nekoagent.Agent, cfg: dict, owner_id,
                   prov_ctrl: dict | None = None, max_id: int = 4096,
                   ttl: float = 20.0) -> list[dict]:
        """只列「我方阵营参与」的前线：[{id, front, sections}]，按 (pid, base, owner) 缓存 ttl 秒。

        游戏里按「前线」键时引擎给玩家显示的可画段，就是 CFront/CFrontSection 这份
        结构——这里读的是同一份数据，不自己算；只是把全世界一千多条前线里没有我方
        参与的（AI 之间的边境）剔掉。

        ``owner_id`` 可以是单个国序号，也可以是**集合**（我方 + 盟友 + 附庸，
        ``live.friendly_country_ids``）——钢铁雄心4 的前线按阵营/战争算，盟友国境
        同样是可画前线（12-05 用户指正）。

        0.16.13：归属 = 前线甲侧首省的控制国（``side_front_scan``，新前线 3 条读、
        已知 id 不重读）；句柄表读不到（假件/结构变了）才退回「逐段采样」老路。
        """
        owners: set[int] = set()
        for o in (owner_id if isinstance(owner_id, (set, frozenset, list, tuple)) else [owner_id]):
            try:
                owners.add(int(o))
            except (TypeError, ValueError):
                continue      # 友邦表里混进来的非数字键（12-05 真机：'16'/'77'）直接丢
        if not owners:
            return []
        key = (ag.pid, ag.base, tuple(sorted(owners)))
        cache = _OUR_FRONTS_CACHE.get(key)
        if cache and time.time() - cache[0] < ttl:
            return list(cache[1])
        # 0.17.1 reader 版：前线归属和段数直接读外部程序的快照，不扫句柄表也不读 DLL
        rd = getattr(self._live, "reader", None)
        if rd is not None and rd.enabled():
            rd.ensure_running()
            rows = rd.fronts(max_age=30.0)
            if rows is not None:
                out = [{"id": int(r["id"]), "front": int(r.get("addr") or 0),
                        "sections": len(r.get("secs") or [])}
                       for r in rows if int(r.get("owner") or 0) in owners and int(r["id"]) <= max_id]
                _OUR_FRONTS_CACHE[key] = (time.time(), list(out))
                return out
        out: list[dict] = []
        if self.handle_entries(ag, FRONT_TYPE):
            for row in self.side_front_scan(ag, owners)["fronts"]:
                if row["id"] > max_id:
                    continue
                try:
                    size = ag.d(row["front"] + cfg["off_front_sec_count"])
                except Exception:  # noqa: BLE001
                    size = 0
                out.append({"id": row["id"], "front": row["front"], "sections": size})
        else:
            for row in self.fronts():
                if row["id"] > max_id:
                    continue
                front = row["obj"]
                size = int(row.get("sections") or 0)
                if size <= 0:
                    continue
                try:
                    sec = ag.q(front + cfg["off_front_sections"])
                    sec = ag.q(sec) if _heap(sec) else 0
                except Exception:  # noqa: BLE001
                    continue
                if not _heap(sec):
                    continue
                sample = self._first_province_id(ag, sec, 0x38)
                if (not sample) or any((prov_ctrl or {}).get(p) in owners for p in sample):
                    out.append({"id": row["id"], "front": front, "sections": size})
        _OUR_FRONTS_CACHE[key] = (time.time(), list(out))
        return out

    # ── 画线 ──────────────────────────────────

    def _group_division_armies(self, ag: nekoagent.Agent, gid: int,
                              group_addr: int, country_addr: int) -> list[int]:
        """arg6 元素来源（p310 真机验证）：该集团军的师本体 CArmy 指针列表。

        两条硬数据源交叉：save OOB 名册（state_cache → oob.army_groups →
        armies[id==gid].divisions[*].id）∩ 玩家国 CCountry+0x2f8 的 CArmy
        列表（虚表过滤，+0x24=师 id）。匹配失败返回 []（调用方回落空名单）。
        """
        msize = ag.d(group_addr + 0x64)
        if msize <= 0:
            return []
        try:
            sc = json.loads((Path(self._live._data_dir) / "state_cache.json")
                            .read_text(encoding="utf8"))
        except Exception:  # noqa: BLE001 没有存档快照就没有名册
            return []
        oob = sc.get("oob") or {}
        army = None
        for grp in oob.get("army_groups") or []:
            for a in grp.get("armies") or []:
                if int(a.get("id") or 0) == gid:
                    army = a
                    break
            if army:
                break
        if army is None:
            for a in oob.get("direct_armies") or []:
                if int(a.get("id") or 0) == gid:
                    army = a
                    break
        if not army:
            return []
        div_ids = [int(d.get("id") or 0) for d in army.get("divisions") or []]
        try:
            ddata = ag.q(country_addr + 0x2F8)
            dsize = ag.d(country_addr + 0x304)
        except Exception:  # noqa: BLE001
            return []
        army_vt = int(self._live._vt("CArmy")) + ag.base
        by_id = {}
        for k in range(min(dsize, 1000)):
            a = ag.q(ddata + k * 8)
            if _heap(a) and ag.q(a) == army_vt:
                by_id[ag.d(a + 0x24)] = a
        return [by_id[i] for i in div_ids if i in by_id]

    # ── 阶段②：将领任命（0.15.2）──────────────────

    def scan_character_arrays(self, ag, country_addr: int,
                              max_fields: int = 0x800) -> list[dict]:
        """将领名单容器发现（只读）。CCountry 上按 8 字节步长扫指针字段，
        识别「PdxArray 且元素 +0x10 句柄 type ∈ {CCharacter=73,
        CArmyLeader=4713}」的候选容器。真机跑一次即可钉死偏移。"""
        out = []
        for off in range(0x10, max_fields, 8):
            try:
                ptr = ag.q(country_addr + off)
            except Exception:  # noqa: BLE001
                continue
            if not _heap(ptr):
                continue
            try:
                data = ag.q(ptr)
                size = ag.d(ptr + 0xC)
            except Exception:  # noqa: BLE001
                continue
            if not _heap(data) or size <= 0 or size > 500:
                continue
            try:
                first = ag.q(data)
                if not _heap(first):
                    continue
                htype = ag.d(first + 0x10)
            except Exception:  # noqa: BLE001
                continue
            if htype in (73, 4713):
                out.append({"off": off, "handle_type": htype, "size": size})
        return out

    def appoint_leader(self, gid: int, leader_index: int = 0,
                       country_addr: int = 0, guard: bool = True) -> dict:
        """任命将领（阶段② v0，真机待确认）：CSetArmyLeaderCommand ctor
        0x15cfe90(cmd, 将领Character, 集团军对象) + Post（画线同通道）。

        将领来源 = CCountry 上扫出的最大 Character 数组的第 leader_index 个；
        集团军对象 = 命令组 53:gid（arg3 身份 v0 假设=订单组本体，真机对照
        时若无效改挂 CArmy 本体）。"""
        if guard:
            self._live._guard_write("任命将领")
        ag = self._ag()
        cfg = self._cfg()
        base = ag.base
        if not country_addr:
            raise DrawError("no_target", " appoint_leader 需要 country_addr。",
                            "由工具层传入玩家国地址。")
        army_obj = self.resolve(ag, cfg, GROUP_TYPE, gid)
        if not army_obj:
            raise DrawError("no_group",
                            f"命令组 53:{gid} 不存在。",
                            "先跑 groups() 看清单。")
        hits = self.scan_character_arrays(ag, country_addr)
        if not hits:
            raise DrawError(
                "no_generals",
                "玩家国对象上没扫到 Character/CArmyLeader 名单容器。",
                "真机对照确认容器偏移后把偏移写进 live_symbols。")
        best = max(hits, key=lambda h: h["size"])
        arr_obj = ag.q(country_addr + best["off"])
        data = ag.q(arr_obj)
        n = ag.d(arr_obj + 0xC)
        if leader_index >= n:
            raise DrawError(
                "no_generals",
                f"将领名单只有 {n} 人，取第 {leader_index} 个越界。",
                "换个 leader_index（0 起）。")
        char_obj = ag.q(data + leader_index * 8)
        if not _heap(char_obj):
            raise DrawError("no_generals", "选中的将领元素不是堆对象。",
                            "换个 leader_index。")
        session = self.session_addr(ag, cfg)
        rva_new = int((self._live._build() or {}).get("rva_new") or 0)
        cmd = ag.malloc(_rva(cfg, "cmd_alloc"), rva_new)
        if not _heap(cmd):
            raise DrawError("failed", "引擎没给出命令对象的内存。")
        ag.write(cmd, b"\x00" * _rva(cfg, "cmd_alloc"))
        ag.call6(base + _rva(cfg, "rva_set_army_leader_ctor"),
                 cmd, char_obj, army_obj, 0, 0, 0)
        vt = ag.q(cmd)
        if not vt or not (base <= vt < base + 0x4000000):
            raise DrawError(
                "ctor_verify",
                f"SetArmyLeader ctor 后 cmd+0 虚表异常（{vt:#x}）。",
                "原样反馈；说明 0x15cfe90 的 ABI 与预期不符，"
                "对照逆向进度_编组.md §4 重查。")
        ag.call(base + _rva(cfg, "rva_cmd_post"), session, cmd, 0)
        return {"ok": True, "gid": gid,
                "general_handle": f"{ag.d(char_obj + 0x10):#x}:"
                                  f"{ag.d(char_obj + 0x14):#x}",
                "leader_index": leader_index,
                "container_off": best["off"],
                "container_size": n,
                "session": f"0x{session:x}"}

    # ── 编排层 v0（0.14.8）：前线↔集团军 空间匹配 ─────────

    PROV_VT_RVA = 0x25E6F08   # CProvince vtable（_front_scan / _container_provinces 用）

    def _container_provinces(self, ag, sec: int, off: int, cap: int = 128) -> set[int]:
        """段容器 → 省 id 集合（逐指针校验省虚表，遇到非省指针即停）。

        0.16.6（12-04 静态逆向 + p350 实测）：段 ``+0x38`` = 我方省**唯一**名单
        （订单几何就是它的切片），``+0x50`` = 边境省份对（我方/对方交替）。
        段的身份只认 +0x38 的地名；+0x50 只用来判「与目标国共存」。
        """
        try:
            cptr = ag.q(sec + off)
        except Exception:  # noqa: BLE001
            return set()
        if not _heap(cptr):
            return set()
        prov_vt = ag.base + self.PROV_VT_RVA
        out: set[int] = set()
        step = 32
        for start in range(0, cap, step):
            n = min(step, cap - start)
            try:
                raw = ag.read(cptr + start * 8, 8 * n)
            except Exception:  # noqa: BLE001
                break
            ptrs = struct.unpack("<" + "Q" * (len(raw) // 8), raw)
            stop = False
            for pp in ptrs:
                if not pp or not _heap(pp):
                    stop = True
                    break
                # 每省 2 条命令（虚表 + 省 id），不整读 0xB0（14 条）——
                # 12-05 真机：整读让 59 条前线的普查要 17–25 秒，撞宿主看门狗；
                # 假件/老代理没有 q/d 时退回整读
                try:
                    try:
                        vt_ok = (ag.q(pp) == prov_vt)
                        pid = ag.d(pp + 0xAC) if vt_ok else None
                    except AttributeError:
                        pr = ag.read(pp, 0xB0)
                        vt_ok = struct.unpack("<Q", pr[:8])[0] == prov_vt
                        pid = struct.unpack("<I", pr[0xAC:0xB0])[0] if vt_ok else None
                    if not vt_ok:
                        stop = True
                        break
                    out.add(pid)
                except Exception:  # noqa: BLE001
                    continue
            if stop:
                break
        return out

    def _first_province_id(self, ag, sec: int, off: int, sample: int = 6) -> list[int]:
        """段容器前几个元素的省 id（≤ sample+2 条读）。给 _front_scan 的归属预筛用。

        要采样而不是只看第一个：本土西长段的 +0x38 以斯洛伐克盟方省开头，
        只看第一个会把我方段误筛掉（12-05 真机：border_sections 只剩东普鲁士段）。
        """
        try:
            cptr = ag.q(sec + off)
        except Exception:  # noqa: BLE001
            return []
        if not _heap(cptr):
            return []
        out: list[int] = []
        try:
            raw = ag.read(cptr, 8 * sample)
        except Exception:  # noqa: BLE001
            return out
        prov_vt = ag.base + self.PROV_VT_RVA
        for pp in struct.unpack("<" + "Q" * (len(raw) // 8), raw):
            if not pp or not _heap(pp):
                break
            try:
                # 每省 2 条命令（虚表 + 省 id），不整读 0xB0（14 条）；假件退回整读
                try:
                    vt_ok = (ag.q(pp) == prov_vt)
                    pid = ag.d(pp + 0xAC) if vt_ok else None
                except AttributeError:
                    pr = ag.read(pp, 0xB0)
                    vt_ok = struct.unpack("<Q", pr[:8])[0] == prov_vt
                    pid = struct.unpack("<I", pr[0xAC:0xB0])[0] if vt_ok else None
                if not vt_ok:
                    break
                out.append(pid)
            except Exception:  # noqa: BLE001
                continue
        return out

    def _front_scan(self, ag, cfg, front_addr: int,
                    max_sections: int = 8, owner_filter=None,
                    prov_ctrl: dict | None = None, border_cap: int = 12) -> list[dict]:
        """批量读前线段容器：[{idx, sid, provs_our, provs}]。

        ``provs_our`` = 段 +0x38（我方省唯一名单，身份只认它）；
        ``provs`` = provs_our ∪ 段 +0x50（边境省份对，判「与目标国共存」用）。
        控制者判定走常驻控制图（control_map，整段快扫 1s 级），不在这里
        逐省读——0.15.5 的采样法有偏差（前 8 省恰好全德控就漏掉整条波
        边境前线，2026-11-29 21:20 真机踩案）。
        0.16.6 之前把两容器混读且各截 24 条，「德 N 省」数字是噪声（12-03
        同一东普鲁士段读出 8 / 13），已按档案 §5-8 拆开。

        ``owner_filter`` + ``prov_ctrl``（0.16.7）：全世界 60 多条前线、90 多个段，
        全量读容器每段上百条 RD，宿主里跟面板/哨兵抢锁时 5 秒变 30 秒（12-05
        真机 auto_deploy 两次撞看门狗）。给了归属过滤就先采样段 +0x38 前 6 个省看
        归谁管（盟方省可能排在前面，所以不能只看第一个），一个我方省都没有的段直接跳过。
        """
        out: list[dict] = []
        try:
            arr = ag.q(front_addr + cfg["off_front_sections"])
            count = ag.d(front_addr + cfg["off_front_sec_count"])
        except Exception:  # noqa: BLE001
            return out
        if not _heap(arr) or count <= 0:
            return out
        try:
            raw = ag.read(arr, 8 * min(count, max_sections))
        except Exception:  # noqa: BLE001
            return out
        secs = struct.unpack("<" + "Q" * min(count, max_sections), raw)
        do_filter = bool(prov_ctrl) and owner_filter is not None
        owners = (set(owner_filter) if isinstance(owner_filter, (set, frozenset, list, tuple))
                  else {int(owner_filter)}) if do_filter else set()
        for idx, sec in enumerate(secs):
            if not _heap(sec):
                continue
            try:
                sid = ag.d(sec + 0x10)
            except Exception:  # noqa: BLE001
                continue
            if do_filter:
                sample = self._first_province_id(ag, sec, 0x38)
                # 采样里一个我方阵营的省都没有才跳过；读不到（空段/假件）就不筛，宁可多读不漏段
                if sample and not any(prov_ctrl.get(p) in owners for p in sample):
                    continue
            ent = {"idx": idx, "sid": sid,
                   "provs_our": self._container_provinces(ag, sec, 0x38, 128)}
            # +0x50 只用来认「对面是谁」，采样前 border_cap 个边境对即可（省读）
            ent["provs"] = ent["provs_our"] | self._container_provinces(ag, sec, 0x50, border_cap)
            # 段里对面的省：认敌国用（采样）
            ent["provs_enemy"] = self._container_provinces(ag, sec, 0x50, border_cap) - ent["provs_our"]
            out.append(ent)
        return out

    def auto_deploy(self, target_name: str, target_addr: int,
                    country_addr: int, groups: list[int] | None = None,
                    guard: bool = True,
                    progress=None) -> dict:
        """编排层 v1：自动识别「我方与 target 的全部前线」，按集团军师位置
        就近分配，逐前线画线（arg6 = 该集团军师本体名单，p310 验证）。

        空间匹配：师所在省 ∈ 前线省集合 = 直接命中（权重 10）；零命中时
        按邻接数（师省的邻省 ∈ 前线省集合）计分。集团军按师数降序贪心，
        一条前线一个集团军（用户场景：东普鲁士集团军→东普鲁士前线、
        本土集团军→波兰西部前线）。
        """
        if guard:
            self._live._guard_write("引擎画线（自动编排）")
        ag = self._ag()
        cfg = self._cfg()
        ger_id = ag.d(country_addr + 0x18)
        tgt_id = ag.d(target_addr + 0x18)

        # 1. 候选「段」（0.15.6 按段配对）：段容器全量省 × 控制图判定共存。
        #    66:2 双段（段1=东普鲁士侧/段2=波兰西侧）＝用户理想的两个前线
        #    ——同一条前线的两个段各画各的订单、各带各的师名单。
        #    控制者走常驻控制图（全量、无采样偏差——0.15.5 的采样法把
        #    波西边境段整条漏掉，真机踩案 21:20）。
        # 0.15.10：控制图与后台扫描互相让位会「暂时读不到」——重试等待，
        # 不再一次失败就放弃（真机踩案 21:42：两次让位后第三次才成）。
        # 0.16.6：改 peek 版——非 peek 一见 tool_active 就让位，原来那 4×6 秒
        # 重试其实是在等 tool 标记过期（白耗 24 秒）。peek 只读缓存，冷了就起后台扫。
        ctrl = {}
        for attempt in range(3):
            ctrl = (self._live.control_map(peek_only=True, max_stale=1800.0) or {})
            if ctrl.get("prov_ctrl"):
                break
            self._live.control_map_background(force=True)
            if progress:
                progress(f"等控制图扫描（第 {attempt + 1} 次）…")
            # 0.16.7：最多等 2×3 秒。原来 4×6=24 秒是在等 tool 标记过期，现在
            # 宿主里版图扫描本身就要 5–24 秒，干等必撞 30 秒看门狗（12-05 两次）
            if attempt < 2:
                time.sleep(3.0)
        prov_ctrl = ctrl.get("prov_ctrl") or {}
        # 0.15.12：磁盘缓存读回的键是字符串——统一归一化成 int
        try:
            prov_ctrl = {int(k): int(v) for k, v in prov_ctrl.items()}
        except (TypeError, ValueError):
            pass
        if not prov_ctrl:
            raise DrawError(
                "no_ctrl",
                "控制图还没扫出来（控制者判定需要它）——面板顶部进度条第 4 步。",
                "等进度条走完（首扫 5–25 秒）再试，或先跑 efronts 看清单。",
            )
        # 0.16.8：只看「我方参与」的前线（游戏前线工具显示的那份段清单），
        # 全世界 60 多条前线全读在宿主里会撞 30 秒看门狗
        # 0.16.10：我方 = 自己 + 盟友 + 附庸（friendly_country_ids）；前线按阵营/战争算
        friendly = {ger_id}
        try:
            f = self._live.friendly_country_ids(ag, country_addr)
            if f:
                friendly = set(f)
        except Exception:  # noqa: BLE001 假件/缓存冷 → 只按自己算
            pass
        fronts = self.our_fronts(ag, cfg, friendly, prov_ctrl)
        sections_by_fi: dict[int, list[dict]] = {}
        total = len(fronts)
        for row_i, row in enumerate(fronts):
            if progress:
                progress(f"识别前线 {row_i + 1}/{total}")
            fid = row["id"]
            front = row["front"]
            for ent in self._front_scan(ag, cfg, front, owner_filter=friendly,
                                        prov_ctrl=prov_ctrl):
                g = sum(1 for p in ent["provs_our"]
                        if prov_ctrl.get(p) in friendly)
                t = sum(1 for p in ent["provs"]
                        if prov_ctrl.get(p) == tgt_id)
                if g and t:
                    sections_by_fi.setdefault(fid, []).append(
                        {"fi": fid, "idx": ent["idx"], "sid": ent["sid"],
                         "provs": set(ent["provs"]), "provs_our": set(ent["provs_our"]),
                         "ger": g, "tgt": t})
        if not sections_by_fi:
            raise DrawError(
                "no_front",
                f"引擎当前没有「我方-{target_name}」共存的边境段",
                "等引擎整点重算，或确认两国有接壤。",
            )

        # 2. 集团军清单（save OOB）+ 师本体桥 + 师位置（CArmy+0x38 省）
        sc_path = Path(self._live._data_dir) / "state_cache.json"
        sc = json.loads(sc_path.read_text(encoding="utf8"))
        oob = sc.get("oob") or {}
        ddata = ag.q(country_addr + 0x2F8)
        dsize = ag.d(country_addr + 0x304)
        army_vt = int(self._live._vt("CArmy")) + ag.base
        by_id = {}
        for k in range(min(dsize, 1000)):
            a = ag.q(ddata + k * 8)
            if _heap(a) and ag.q(a) == army_vt:
                by_id[ag.d(a + 0x24)] = a
        armies = []
        for grp in oob.get("army_groups") or []:
            for a in grp.get("armies") or []:
                aid = int(a.get("id") or 0)
                ids = [int(d.get("id") or 0) for d in a.get("divisions") or []]
                ptrs = [by_id[i] for i in ids if i in by_id]
                provs = set()
                for p in ptrs:
                    try:
                        pv = ag.d(p + 0x38)
                        if 0 < pv < 40000:
                            provs.add(pv)
                    except Exception:  # noqa: BLE001
                        continue
                armies.append({"gid": aid, "name": a.get("name") or "",
                               "count": len(ids), "ptrs": ptrs,
                               "provs": provs})
        if groups:
            armies = [a for a in armies if a["gid"] in groups]
        armies = [a for a in armies if a["ptrs"]]
        if not armies:
            raise DrawError(
                "no_group",
                "存档名册里的集团军在内存里一个都对不上（可能是新开的局）。",
                "先存个档让名册刷新，或先手动接管一个集团军。",
            )

        # 3+4. 迭代式段级配对（0.15.7）：引擎在**每个订单落位后会重排前线
        #    段**（p322 实测：画完段0 后重扫，段数组已重建重编号）——所以
        #    每画一条就重扫该前线的段，再给下一个军匹配。每轮取「集团军×
        #    可用段」组合里 BFS 得分最高的一对（score = Σ(4 - 师省到段的
        #    图上距离)，≤3 步才计），一个段一个集团军、一个集团军一个段。
        adj = self._live.adjacency() or {}
        pending = sorted(armies, key=lambda a: -a["count"])
        matched = []
        drawn = 0
        report_rows = []
        used_g: set[int] = set()
        used_s: set[tuple] = set()

        def bfs_dist(s: dict) -> dict:
            dist = {p: 0 for p in s["provs"]}
            frontier = set(s["provs"])
            for d in range(1, 4):
                nxt = set()
                for pv in frontier:
                    for nb in adj.get(pv, ()):
                        if nb not in dist:
                            dist[nb] = d
                            nxt.add(nb)
                frontier = nxt
            return dist

        while pending:
            avail = []
            for fi, slist in sections_by_fi.items():
                for s in slist:
                    # 0.15.11：段允许多个集团军共享（各画各的订单、各带各
                    # 的师名单）——不再一条段只给一个军。
                    s["dist"] = bfs_dist(s)
                    avail.append((fi, s))
            best = None
            for a in pending:
                for fi, s in avail:
                    score = sum(4 - s["dist"].get(pv, 9)
                                for pv in a["provs"] if pv in s["dist"])
                    if score > 0 and (best is None or score > best[0]):
                        best = (score, a, s, fi)
            if best is None:
                break
            score, a, s, fi = best
            if progress:
                progress(f"画线 {len(matched) + 1}：{a['name']} → "
                         f"66:{fi} 段{s['idx']}")
            try:
                r = self.draw(a["gid"], fi, s["idx"], guard=False,
                              country_addr=country_addr)
            except DrawError:
                # 段刚被引擎重排过导致预检失败：作废该段，下一轮重试
                used_s.add((fi, s["idx"]))
                continue
            drawn += 1
            matched.append(a)
            used_g.add(a["gid"])
            used_s.add((fi, s["idx"]))
            report_rows.append({"gi": a["gid"], "name": a["name"],
                                "fi": fi, "sec_idx": s["idx"],
                                "sid": s["sid"], "divisions": a["count"],
                                "divisions_assigned": r.get(
                                    "divisions_assigned", 0),
                                "score": score, "ok": r.get("ok")})
            pending = [x for x in pending if x["gid"] != a["gid"]]
            # 订单落位后引擎可能重排该前线的段——立即重扫刷新可用段
            front = self.resolve(ag, cfg, 66, fi)
            if front:
                fresh = []
                for ent in self._front_scan(ag, cfg, front, owner_filter=friendly,
                                            prov_ctrl=prov_ctrl):
                    g = sum(1 for p in ent["provs_our"]
                            if prov_ctrl.get(p) in friendly)
                    t = sum(1 for p in ent["provs"]
                            if prov_ctrl.get(p) == tgt_id)
                    if g and t:
                        fresh.append({"fi": fi, "idx": ent["idx"],
                                      "sid": ent["sid"],
                                      "provs": set(ent["provs"]),
                                      "provs_our": set(ent["provs_our"])})
                sections_by_fi[fi] = fresh
        unmatched = [a["name"] for a in armies if a["gid"] not in used_g]
        # 0.16.4：sections 里的 provs/dist 是 set/dict（不可 JSON 序列化），
        # 原样回传会让宿主序列化炸掉（真机踩案 12-03 05:48「序列化炸了」）
        # ——只回传标量摘要。
        safe_sections = {
            fi: [{"idx": s["idx"], "sid": s["sid"],
                  "ger": s.get("ger", 0), "tgt": s.get("tgt", 0)}
                 for s in slist]
            for fi, slist in sections_by_fi.items()}
        return {"ok": True, "drawn": drawn,
                "sections": safe_sections, "rows": report_rows,
                "unmatched_armies": unmatched}

    def draw(self, gi: int, fi: int, idx: int = -1, guard: bool = True,
             country_addr: int = 0, section_hint: list[int] | None = None,
             stability_check: bool = True) -> dict:
        """把前线 66:fi 的第 idx 段挂到命令组 53:gi（idx=-1 自动挑第一条合法段）。

        序列照抄 _p299_minimal.js 实弹成功的每一步，一步不省：
        解析 → 段预检 → 清零 0x80 → RootCtor → 命令头校验 → Post。

        0.16.6：
        - ``section_hint``（省 id 列表，来自 hoi4_border_sections 的「我方省id」）：
          段身份只认省名单——引擎会重排段数组，光靠 idx 会画错段；给了 hint 就按
          段 +0x38 名单与 hint 的重合度挑段（重合 <30% 且 <3 省视为没找到）。
        - ``stability_check``：读档后引擎异步重建段结构约 1–2 分钟（档案 §9 实验 I），
          画前对目标段 +0x38 名单两次读（隔 1.5 秒）不一致就拒绝（bad_section）。
        - Post 前把 cmd+0x68（ctor 第 7 参，CALL6 传不到的栈残留）写 0（0.16.5）。
        """
        if guard:
            # 版本闸：偏移和 RVA 绑 1.16.9，exe 变了就只读不写
            self._live._guard_write("引擎画线")
        ag = self._ag()
        cfg = self._cfg()
        base = ag.base

        group = self.resolve(ag, cfg, GROUP_TYPE, gi)
        if not group:
            raise DrawError(
                "no_group",
                f"命令组 53:{gi} 在内存里不存在（现在有：{self.scan_type(ag, cfg, GROUP_TYPE)}）。",
                "选中一支部队再让引擎建组，或者换一个组 id（先跑 groups() 看）。",
            )
        front = self.resolve(ag, cfg, FRONT_TYPE, fi)
        if not front:
            raise DrawError(
                "no_front",
                f"前线 66:{fi} 在内存里不存在（现在有：{self.scan_type(ag, cfg, FRONT_TYPE)}）。",
                "先跑 fronts() 看看引擎现在算了哪几条线。",
            )

        arr = ag.q(front + _rva(cfg, "off_front_sections"))
        count = ag.d(front + _rva(cfg, "off_front_sec_count"))
        if not _heap(arr) or count <= 0:
            raise DrawError(
                "bad_section",
                f"前线 66:{fi} 没有候选段（数组指针 {'堆外' if not _heap(arr) else '正常'}，"
                f"数量 {count}）——这条线可能还没被引擎重算出来。",
                "换个 fi，或等引擎下一个整点重算后再试。",
            )

        # 段预检：[sec+0x18] -> 所属 CFront*，其 +0x10 低 dword 必须是 66
        valid: list[tuple[int, int]] = []
        for i in range(count):
            sec = ag.q(arr + i * 8)
            if not _heap(sec):
                continue
            fobj = ag.q(sec + _rva(cfg, "off_section_front_ptr"))
            if _heap(fobj) and ag.d(fobj + _rva(cfg, "off_section_id")) == FRONT_TYPE:
                valid.append((i, sec))
        if not valid:
            raise DrawError(
                "bad_section",
                f"前线 66:{fi} 的 {count} 个段里没有一条通过自洽校验"
                "（段的所属前线指针为空或不指回 66）。",
                "这条线可能是引擎正在重算的半成品，等几秒重试或换 fi。",
            )

        our_by_idx: dict[int, set[int]] = {}
        if section_hint:
            hint = {int(p) for p in section_hint}
            best_i, best_overlap = -1, 0
            for i, sec in valid:
                ours = self._container_provinces(ag, sec, 0x38, 128)
                our_by_idx[i] = ours
                ov = len(ours & hint)
                if ov > best_overlap:
                    best_i, best_overlap = i, ov
            if best_i < 0 or (best_overlap < 3 and best_overlap < 0.3 * len(hint)):
                raise DrawError(
                    "bad_section",
                    f"前线 66:{fi} 里没有一段的省名单对得上你给的省（最大重合 {best_overlap}）"
                    "——引擎可能已重排/重建了段。",
                    "重新调 hoi4_border_sections 取最新段清单再画。",
                )
            used_idx, section = best_i, dict(valid)[best_i]
        else:
            section = 0
            used_idx = -1
            order = [i for i, _ in valid if i == idx] + [i for i, _ in valid if i != idx]
            pick = dict(valid)
            for i in order:
                section, used_idx = pick[i], i
                break

        # 结构稳定闸：段 +0x38 名单两次读（隔 1.5 秒）必须一致（读档后重建窗口）
        our_ids: set[int] = our_by_idx.get(used_idx) or self._container_provinces(ag, section, 0x38, 128)
        if stability_check and our_ids:
            time.sleep(1.5)
            again = self._container_provinces(ag, section, 0x38, 128)
            if again != our_ids:
                raise DrawError(
                    "bad_section",
                    "目标段的省名单 1.5 秒内变了——引擎正在重建前线结构（读档后 1–2 分钟内常见）。",
                    "等 1–2 分钟再画；画前先用 hoi4_border_sections 确认段清单稳定。",
                )

        rva_new = int((self._live._build() or {}).get("rva_new") or 0)

        # 0.14.6：arg6 = 该集团军的师本体名单（p310 真机验证：arg6 空 = 画线
        # 不派师，空订单会被引擎 tick 清理）。师本体来自 save OOB 名册 ∩
        # 玩家国 CArmy 列表（+0x24 师 id 桥）。无名册/无师时回落 {NULL,0}。
        div_armies: list[int] = []
        if country_addr:
            try:
                div_armies = self._group_division_armies(
                    ag, gi, group, country_addr)
            except Exception:  # noqa: BLE001 名册缺失按空名单处理
                div_armies = []

        cmd = ag.malloc(_rva(cfg, "cmd_alloc"), rva_new)
        if not _heap(cmd):
            raise DrawError("failed", "引擎没给出命令对象的内存。")
        arg6 = ag.malloc(_rva(cfg, "arg6_alloc"), rva_new)
        if not _heap(arg6):
            raise DrawError("failed", "引擎没给出 arg6 包装的内存。")
        ag.write(cmd, b"\x00" * _rva(cfg, "cmd_alloc"))
        ag.write(arg6, b"\x00" * _rva(cfg, "arg6_alloc"))   # {NULL, 0}：数量 0 即跳过
        if div_armies:
            array_buf = ag.malloc(8 * len(div_armies), rva_new)
            if not _heap(array_buf):
                raise DrawError("failed", "引擎没给出师名单数组的内存。")
            for k, a in enumerate(div_armies):
                ag.write(array_buf + k * 8, struct.pack("<Q", a))
            ag.write(arg6, struct.pack("<Q", array_buf))
            ag.write(arg6 + 0x8, struct.pack("<I", len(div_armies)))
            ag.write(arg6 + 0xC, struct.pack("<I", len(div_armies)))

        session = self.session_addr(ag, cfg)

        try:
            ag.call6(base + _rva(cfg, "rva_order_root_ctor"),
                     cmd, group, section, 0, _rva(cfg, "ctor_stack1"), arg6)
        except nekoagent.AgentError as exc:
            if "CALL6" in str(exc):
                raise DrawError(
                    "agent_old",
                    "游戏里的代理不认识 CALL6——它是旧版 DLL。",
                    "让用户完全退出游戏再开一次，插件会把新版代理注进去。",
                ) from None
            raise
        except nekoagent.AgentError:
            raise

        gref_lo = ag.d(cmd + _rva(cfg, "off_cmd_group_ref"))
        if gref_lo != GROUP_TYPE:
            raise DrawError(
                "ctor_verify",
                f"构造完命令头校验没过：cmd+0x30 低 dword 是 {gref_lo:#x}，"
                f"不是命令组 type {GROUP_TYPE}。这条命令不能投。",
                "原样反馈；连续出现说明 0x15ced70 的 ABI 在这个版本上变了。",
            )
        front_handle = ag.q(cmd + _rva(cfg, "off_cmd_group_ref") + 0x20)  # +0x50
        section_id = ag.d(cmd + _rva(cfg, "off_cmd_group_ref") + 0x28)    # +0x58
        # 0.16.5：第 7 参归零（见 OFF_CMD_FLAG）——只写我们自己 malloc 的命令对象
        ag.write(cmd + OFF_CMD_FLAG, b"\x00")

        # 入队。p299 的教训：Post 的 this 是会话对象；闸门只在命令执行瞬间关着，
        # 从窗口过程钩子（两条命令之间）投递与 p285 观测的语义一致。
        ag.call(base + _rva(cfg, "rva_cmd_post"), session, cmd, 0)

        return {
            "ok": True,
            "group": f"{GROUP_TYPE}:{gi}",
            "front": f"{FRONT_TYPE}:{fi}",
            "section_idx": used_idx,
            "section_count": count,
            "section_id": section_id,
            "front_handle": f"0x{front_handle:x}",
            "session": f"0x{session:x}",
            "divisions_assigned": len(div_armies),
            "section_provinces": sorted(our_ids),
            "section_matched_by": "province_hint" if section_hint else "index",
            # 实例在下一 tick 才由 Execute 建出来：稍后用 instance_geometry() 读回判段
            "verify_hint": "等游戏运行 ≥3 秒后调 hoi4_front_geometry(gi) 读实例判段",
        }

    # ── 实例读回（0.16.5，12-04 静态逆向 + p354 真机）────────────

    def instance_geometry(self, gi: int) -> dict:
        """读命令组 53:gi 的前线订单实例，返回渲染几何落在哪段（判据不再靠人眼）。

        Execute（0x15dd680）给组 new 一个 COrderInstance（0x3b8 字节，类型 2），
        按段 id 用 CFront::GetSection（0xde8100）找段，把段 +0x38 省名单切片写进
        inst+0x90（CPdxArray<int>，省 id）——渲染几何就是这份省 id 列表。
        组内实例数组在 group+0x90（数量 group+0x9c）。
        """
        ag = self._ag()
        cfg = self._cfg()
        base = ag.base
        group = self.resolve(ag, cfg, GROUP_TYPE, gi)
        if not group:
            raise DrawError("no_group", f"命令组 53:{gi} 不存在。", "先跑 groups() 看清单。")
        try:
            arr = ag.q(group + 0x90)
            n = ag.d(group + 0x9c)
        except Exception as exc:  # noqa: BLE001
            raise DrawError("failed", f"读组 53:{gi} 的实例数组失败：{exc}") from None
        if not _heap(arr) or n <= 0 or n > 64:
            return {"ok": True, "group": f"{GROUP_TYPE}:{gi}", "instances": [],
                    "front_geometry": "none"}
        rows: list[dict] = []
        for i in range(n):
            try:
                inst = ag.q(arr + i * 8)
            except Exception:  # noqa: BLE001
                continue
            if not _heap(inst) or ag.q(inst) != base + ORDER_INSTANCE_VT:
                continue
            try:
                typ = ag.d(inst + 0x40)
                fh = ag.q(inst + 0x278)
                sid = ag.d(inst + 0x280)
                a, b = ag.d(inst + 0x284), ag.d(inst + 0x288)
                flag = ag.d(inst + 0x380) & 0xFF
                data = ag.q(inst + 0x90)
                size = ag.d(inst + 0x9c)
                ids: list[int] = []
                if _heap(data) and 0 < size <= 4096:
                    ids = list(struct.unpack("<" + "i" * size, ag.read(data, 4 * size)))
            except Exception:  # noqa: BLE001
                continue
            ep = sum(1 for p in ids if p in EP_IDS)
            hm = sum(1 for p in ids if p in HOME_IDS)
            where = ("east_prussia" if ep and not hm else
                     "home_west" if hm and not ep else
                     "empty" if not ids else "mixed")
            rows.append({"index": i, "type": typ,
                         "front": f"{fh & 0xFFFFFFFF}:{fh >> 32}" if fh else "",
                         "section_id": sid, "range": [a, b], "flag": flag,
                         "provinces": len(ids), "east_prussia": ep, "home_west": hm,
                         "geometry": where})
        fronts = [r for r in rows if r["type"] == INST_TYPE_FRONT and r["geometry"] != "empty"]
        return {"ok": True, "group": f"{GROUP_TYPE}:{gi}", "instances": rows,
                "front_geometry": fronts[-1]["geometry"] if fronts else "none"}

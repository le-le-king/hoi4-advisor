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
from pathlib import Path

from . import nekoagent

__all__ = ["DrawError", "EngineDraw", "handle_u64", "GROUP_TYPE", "FRONT_TYPE"]

GROUP_TYPE = 53   # COrdersGroup 的 handle type（p299 实测）
FRONT_TYPE = 66   # CFront 的 handle type（p299 实测）

_MAX_HANDLE_ID = 0x40     # p299 scan 同款上界：两类对象的 id 都远小于这个
_MISS_CUTOFF = 12         # 连续解析不到就停，id 是稠密分配的，别白跑 64 轮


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

    def fronts(self) -> list[dict]:
        """现役前线清单：66:id、段数、第一条合法段的下标。"""
        ag = self._ag()
        cfg = self._cfg()
        rows: list[dict] = []
        for hid in self.scan_type(ag, cfg, FRONT_TYPE):
            front = self.resolve(ag, cfg, FRONT_TYPE, hid)
            arr = ag.q(front + _rva(cfg, "off_front_sections"))
            count = ag.d(front + _rva(cfg, "off_front_sec_count"))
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
                         "sections": count, "first_ok": first_ok})
        return rows

    def groups(self) -> list[int]:
        """现役命令组清单（53:id）。哪个 id 对应哪个集团军，阶段 3 接。"""
        ag = self._ag()
        return self.scan_type(ag, self._cfg(), GROUP_TYPE)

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
        ghandle = ag.q(char_obj + 0x10)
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

    def _front_scan(self, ag, cfg, front_addr: int,
                    max_sections: int = 8) -> list[dict]:
        """批量读前线段容器：[{idx, sid, provs}]（数组序 + 段 id + 全量省）。

        控制者判定走常驻控制图（control_map，整段快扫 1s 级），不在这里
        逐省读——0.15.5 的采样法有偏差（前 8 省恰好全德控就漏掉整条波
        边境前线，2026-11-29 21:20 真机踩案）。"""
        out: list[dict] = []
        prov_vt = ag.base + 0x25E6F08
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
        for idx, sec in enumerate(secs):
            if not _heap(sec):
                continue
            try:
                sid = ag.d(sec + 0x10)
            except Exception:  # noqa: BLE001
                continue
            ent = {"idx": idx, "sid": sid, "provs": set()}
            for off in (0x38, 0x50):
                try:
                    cptr = ag.q(sec + off)
                except Exception:  # noqa: BLE001
                    continue
                if not _heap(cptr):
                    continue
                try:
                    buf = ag.read(cptr, 8 * 24)
                except Exception:  # noqa: BLE001
                    continue
                for pp in struct.unpack("<24Q", buf):
                    if not pp or not _heap(pp):
                        continue
                    try:
                        pr = ag.read(pp, 0xB0)
                    except Exception:  # noqa: BLE001
                        continue
                    vt = struct.unpack("<Q", pr[:8])[0]
                    if vt == ag.base + 0x25E6F08:
                        ent["provs"].add(struct.unpack("<I",
                                                       pr[0xAC:0xB0])[0])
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
        prov_vt = ag.base + 0x25E6F08

        # 1. 候选「段」（0.15.6 按段配对）：段容器全量省 × 控制图判定共存。
        #    66:2 双段（段1=东普鲁士侧/段2=波兰西侧）＝用户理想的两个前线
        #    ——同一条前线的两个段各画各的订单、各带各的师名单。
        #    控制者走常驻控制图（全量、无采样偏差——0.15.5 的采样法把
        #    波西边境段整条漏掉，真机踩案 21:20）。
        fronts = self.fronts()
        ctrl = (self._live.control_map(max_stale=1800) or {})
        prov_ctrl = ctrl.get("prov_ctrl") or {}
        if not prov_ctrl:
            raise DrawError(
                "no_ctrl",
                "控制图还没扫出来（控制者判定需要它）。",
                "等面板/哨兵扫完一遍控制图再试。",
            )
        sections_by_fi: dict[int, list[dict]] = {}
        total = len(fronts)
        for row_i, row in enumerate(fronts):
            if progress:
                progress(f"识别前线 {row_i + 1}/{total}")
            fid = row["id"]
            front = self.resolve(ag, cfg, 66, fid)
            if not front:
                continue
            for ent in self._front_scan(ag, cfg, front):
                g = sum(1 for p in ent["provs"]
                        if prov_ctrl.get(p) == ger_id)
                t = sum(1 for p in ent["provs"]
                        if prov_ctrl.get(p) == tgt_id)
                if g and t:
                    sections_by_fi.setdefault(fid, []).append(
                        {"fi": fid, "idx": ent["idx"], "sid": ent["sid"],
                         "provs": set(ent["provs"]), "ger": g, "tgt": t})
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
                    if (fi, s["idx"]) in used_s:
                        continue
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
                for ent in self._front_scan(ag, cfg, front):
                    g = sum(1 for p in ent["provs"]
                            if prov_ctrl.get(p) == ger_id)
                    t = sum(1 for p in ent["provs"]
                            if prov_ctrl.get(p) == tgt_id)
                    if g and t:
                        fresh.append({"fi": fi, "idx": ent["idx"],
                                      "sid": ent["sid"],
                                      "provs": set(ent["provs"])})
                sections_by_fi[fi] = fresh
        unmatched = [a["name"] for a in armies if a["gid"] not in used_g]
        return {"ok": True, "drawn": drawn,
                "sections": sections_by_fi, "rows": report_rows,
                "unmatched_armies": unmatched}

    def draw(self, gi: int, fi: int, idx: int = -1, guard: bool = True,
             country_addr: int = 0) -> dict:
        """把前线 66:fi 的第 idx 段挂到命令组 53:gi（idx=-1 自动挑第一条合法段）。

        序列照抄 _p299_minimal.js 实弹成功的每一步，一步不省：
        解析 → 段预检 → 清零 0x80 → RootCtor → 命令头校验 → Post。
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
        order = list(range(count)) if 0 <= idx < count else range(count)
        section = 0
        used_idx = -1
        for i in order:
            sec = ag.q(arr + i * 8)
            if not _heap(sec):
                continue
            fobj = ag.q(sec + _rva(cfg, "off_section_front_ptr"))
            if _heap(fobj) and ag.d(fobj + _rva(cfg, "off_section_id")) == FRONT_TYPE:
                section, used_idx = sec, i
                break
        if not section:
            raise DrawError(
                "bad_section",
                f"前线 66:{fi} 的 {count} 个段里没有一条通过自洽校验"
                "（段的所属前线指针为空或不指回 66）。",
                "这条线可能是引擎正在重算的半成品，等几秒重试或换 fi。",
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
        }

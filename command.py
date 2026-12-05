"""接管一支部队并指挥它（0.9.15）。

## 两层数据怎么接起来的

- **编组（谁属于哪个集团军）只在存档里**：`countries.<TAG>.theatres.theatre[]`
  → `orders_group[]`（集团军）→ `member[].unit.id`（师 id）。内存里没逆出
  `CArmy → ArmyGroup` 的指针链（0.9.9 试过，读出来是空的）。
- **位置和实时状态只在内存里**：`CArmy + 0x24` 就是同一个师 id
  （0.9.15 真机确认：228/228 命中、无重复、位置一致率 100%）。

所以认领一个集团军 = 拿存档里的师 id 列表，去内存按 id 换地址。编组变化很慢、
师 id 稳定，存档旧几分钟不影响。**这是唯一被验证过的可靠接法，不猜。**

## 安全边界（写死在代码里）

1. 只指挥**玩家自己国家**的师（地址来自玩家国家的师列表，绝不碰别国）。
2. 指挥权必须**显式接管**，随时可交回；插件重启/换局自动失效。
3. 每次动兵前记下原位置，`release(restore=True)` 可以把师调回去。
4. 玩家手动动过的师**立刻让出**（冲突检测），不再覆盖他的命令。
"""

from __future__ import annotations

import json
import struct
import time
from pathlib import Path

__all__ = ["CommandError", "Commander", "ARMY_ALIASES"]

# 集团军名字的宽松匹配：用户说「第9集团军」「9军」「第九集团军」都要认
ARMY_ALIASES = ("集团军", "军")

# 一句「进攻」最多推几个省 / 最多磨多少秒。两个都是**护栏不是参数**：
# 目的地越多，`move_many` 要逐省算路线，十几个目标省能磨掉半分钟，
# 宿主对一次工具调用的看门狗是 30 秒——超时的话用户看到的是"没反应"。
MAX_TARGETS_PER_ATTACK = 6
ATTACK_BUDGET = 18.0

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_CN_ORD = str.maketrans({"〇": "0", "一": "1", "二": "2", "三": "3", "四": "4",
                         "五": "5", "六": "6", "七": "7", "八": "8", "九": "9"})


# 集团军作战计划对象（COrdersGroup）——0.9.16 真机逆向确认
#   CArmy + 0xA0 -> COrdersGroup*（同集团军全部师共享、不同集团军互不相同：
#                   20/20 一致、20 个指针、34 个未编组师为 0 已验）
#   COrdersGroup + 0x040 motorization_level（20/20 与存档全等）
#   COrdersGroup + 0x048 CTheatre*（战区对象，45 条前线的 owner 都是它）
#   COrdersGroup + 0x060/+0x064 成员数组 cap/size（size=师数，20/20 全等）
#   COrdersGroup + 0x140 名字（内联 UTF-8，如「第9集团军」）
#   COrdersGroup + 0x170 execution_type（20/20 与存档全等，0=待命）
#   COrdersGroup + 0x174 cohesion_type（20/20 全等）
# 全部只读使用；**不写**（写未验证的结构可能坏档）。
OFF_GROUP_PTR = 0xA0
OFF_GROUP_MOTOR = 0x40
OFF_GROUP_THEATRE = 0x48
OFF_GROUP_CAP = 0x60
OFF_GROUP_SIZE = 0x64
OFF_GROUP_NAME = 0x140
OFF_GROUP_EXEC = 0x170
OFF_GROUP_COHESION = 0x174

# execution_type 的已知取值（存档里实际出现过）
EXEC_NAMES = {0: "待命", 1: "执行中", 2: "执行中", 4: "执行中"}


class CommandError(RuntimeError):
    def __init__(self, code: str, msg: str, hint: str = ""):
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.hint = hint


def _norm(text: str) -> str:
    """「第九集团军」→「9集团军」；去掉空格和标点，留下数字+集团军/军。"""
    s = (text or "").strip()
    for sep in (" ", "　", "，", ",", "。", "的"):
        s = s.replace(sep, "")
    out = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "十":
            # 十 / 十三 / 二十 / 二十三
            if i + 1 < len(s) and s[i + 1] in _CN_DIGITS and s[i + 1] != "十":
                out.append(str(10 + _CN_DIGITS[s[i + 1]]))
                i += 2
                continue
            out.append("10")
        elif ch in _CN_DIGITS:
            out.append(str(_CN_DIGITS[ch]))
        else:
            out.append(ch)
        i += 1
    return "".join(out).translate(_CN_ORD)


def _army_key(name: str) -> str:
    """从「第9集团军」里抽「9」；抽不出就返回归一化全名。"""
    s = _norm(name)
    for suffix in ("集团军群", "集团军", "军"):
        if s.endswith(suffix):
            core = s[: -len(suffix)]
            if core.startswith("第"):
                core = core[1:]
            return core or s
    return s


def load_unit_names(data_dir: Path) -> dict[int, str]:
    """uid → 存档里的中文番号（第62步兵师）。

    能这么用是因为**存档的 division id 和内存里的 uid 是同一套编号**：
    1939 德国开局实测两边各 122 个，交集 122，一个不差（`_probe/_p183`）。
    存档解析出来的番号于是可以直接当句柄，不必再给师另起一套 id。

    没有存档缓存就返回空表——那时只能靠 uid 或编制兵种点名。
    """
    try:
        from . import cache as cache_mod
        snap = cache_mod.read_cache(data_dir) or {}
        oob = snap.get("oob") or {}
    except Exception:  # noqa: BLE001
        return {}
    out: dict[int, str] = {}
    groups = [d for grp in (oob.get("army_groups") or [])
              for army in (grp.get("armies") or [])
              for d in (army.get("divisions") or [])]
    groups += list(oob.get("unassigned") or [])
    for d in groups:
        try:
            out[int(d["id"])] = str(d.get("name") or "")
        except (KeyError, TypeError, ValueError):
            continue
    return out


def pick_from(spec: str, units: list[dict],
              names: dict[int, str]) -> dict:
    """把她写的「哪几个师」解析成名单里的师。**只解析，不挑选**。

    三种写法都认，逗号分隔、可以混着写：

    | 写法 | 例子 | 匹配方式 |
    |---|---|---|
    | 内存 uid | `96, 97` | 精确 |
    | 中文番号 | `第3山地师` | 子串（番号没记全也能认） |
    | 编制兵种 | `装甲` / `山地` / `SS` / `摩托化` | 子串匹配编制名 |

    为什么给这么松：**她判断要动哪几个师，代码只负责把她的话翻成地址**。
    翻不出来要如实报哪个词没认出来，而不是悄悄少动几个师。

    返回 `{"units": [...选中...], "uid": [...], "miss": [...没认出的词...]}`。
    """
    def key_of(u: dict) -> int:
        """师的句柄。分配表带 uid；`livegame.units()` 那份只有 addr，就用 addr 顶。"""
        v = u.get("uid")
        if v is None:
            v = u.get("addr")
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0

    raw = (spec or "").strip()
    if not raw:
        return {"units": list(units),
                "uid": [key_of(u) for u in units], "miss": []}
    picked: dict[int, dict] = {}
    miss: list[str] = []
    for piece in raw.replace("，", ",").replace("、", ",").split(","):
        tok = piece.strip()
        if not tok:
            continue
        hit: list[dict] = []
        if tok.isdigit():
            want = int(tok)
            hit = [u for u in units if key_of(u) == want]
        if not hit:
            # 不是 uid，或者那个 uid 不在名单里：再按番号/编制子串找一次。
            # 她写「62」可能是指「第62步兵师」，不该直接报认不出。
            low = tok.lower()
            for u in units:
                nm = names.get(key_of(u)) or ""
                tpl = str(u.get("template") or "")
                if low in nm.lower() or low in tpl.lower():
                    hit.append(u)
        if not hit:
            miss.append(tok)
        for u in hit:
            picked[key_of(u)] = u
    return {"units": list(picked.values()),
            "uid": sorted(picked), "miss": miss}


class Commander:
    """指挥权状态 + 集团军名册 + 目标队列。状态落盘，重启不丢「谁在指挥谁」。"""

    def __init__(self, live, data_dir: Path, log=None) -> None:
        self._live = live
        self._dir = Path(data_dir)
        self._state_path = self._dir / "command_state.json"
        self._log = log or (lambda msg: None)
        self._armies_memo: tuple[float, dict] | None = None

    # ── 名册（来自存档编组缓存） ──────────────────

    def armies(self, max_age: float = 900.0) -> dict[str, dict]:
        """集团军名 → {army_id, ids:[师id], count}。

        数据源是 watcher 解析存档时写的快照缓存 `state_cache.json` 里的
        `oob` 段（0.9.9 起就有，零额外解析成本）。没有缓存就返回 {}，
        调用方必须如实说「还没解析过存档，认不出集团军」，**绝不猜一个**。
        """
        import time as _t
        if self._armies_memo and _t.time() - self._armies_memo[0] < max_age:
            return self._armies_memo[1]
        raw: dict = {}
        cache_file = self._dir / "cache" / "state_cache.json"
        if not cache_file.is_file():
            cache_file = self._dir / "state_cache.json"
        try:
            whole = json.loads(cache_file.read_text(encoding="utf-8"))
            raw = whole.get("oob") or {}
        except Exception:  # noqa: BLE001 缓存坏了就当没有，别炸
            return {}
        if not raw.get("ok"):
            return {}

        table: dict[str, dict] = {}
        # 集团军群下辖的集团军 + 直属集团军（第一版只取第一个群，丢了 194 个师）
        rows = [a for g in (raw.get("army_groups") or []) for a in g.get("armies") or []]
        rows += list(raw.get("direct_armies") or [])
        for a in rows:
            ids = [int(d["id"]) for d in (a.get("divisions") or []) if d.get("id")]
            if not ids:
                continue
            table[str(a.get("name") or f"集团军#{a.get('id')}")] = {
                "army_id": a.get("id"),
                "ids": ids,
                "count": len(ids),
            }
        if table:
            self._armies_memo = (_t.time(), table)
            return table
        return {}

    def groups(self) -> dict[str, dict]:
        """集团军群名 → {ids:[师id], count, armies:[集团军名]}。

        0.16 修：以前只有 armies()，"第1集团军群"会被 find_army 按编号
        匹配落到"第1集团军"（13 个师），75 个师永远凑不齐（真机踩到）。
        """
        raw: dict = {}
        cache_file = self._dir / "cache" / "state_cache.json"
        if not cache_file.is_file():
            cache_file = self._dir / "state_cache.json"
        try:
            raw = json.loads(cache_file.read_text(encoding="utf-8")).get("oob") or {}
        except Exception:  # noqa: BLE001
            return {}
        if not raw.get("ok"):
            return {}
        out: dict[str, dict] = {}
        for g in raw.get("army_groups") or []:
            ids: list[int] = []
            names: list[str] = []
            for a in g.get("armies") or []:
                ids += [int(d["id"]) for d in (a.get("divisions") or [])
                        if d.get("id")]
                names.append(str(a.get("name") or ""))
            if ids:
                out[str(g.get("name") or "集团军群")] = {
                    "ids": ids, "count": len(ids), "armies": names}
        return out

    def find_group(self, text: str) -> tuple[str, dict] | None:
        """按用户说法找集团军群（先精确、再唯一包含）。"""
        table = self.groups()
        want = _norm(text)
        for name, info in table.items():
            if _norm(name) == want:
                return name, info
        hits = [(n, i) for n, i in table.items() if want and want in _norm(n)]
        if len(hits) == 1:
            return hits[0]
        return None

    def find_army(self, text: str) -> tuple[str, dict] | None:
        """按用户说法找集团军。先精确，再按编号唯一匹配；多个候选返回 None。"""
        table = self.armies()
        if not table:
            return None
        want = _norm(text)
        # 1) 全名精确
        for name, info in table.items():
            if _norm(name) == want:
                return name, info
        # 2) 编号匹配（「9」「第9」「9军」「第九集团军」）
        key = _army_key(text)
        if key:
            hits = [(n, i) for n, i in table.items() if _army_key(n) == key]
            if len(hits) == 1:
                return hits[0]
            # 3) 唯一包含
            hits = [(n, i) for n, i in table.items() if key in _army_key(n)]
            if len(hits) == 1:
                return hits[0]
        return None

    def candidates(self, limit: int = 12) -> list[str]:
        return sorted(self.armies().keys())[:limit]

    # ── 指挥权状态 ────────────────────────────

    def _read_state(self) -> dict:
        if not self._state_path.is_file():
            return {}
        try:
            return json.loads(self._state_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def _write_state(self, st: dict) -> None:
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1),
                           encoding="utf-8")
            tmp.replace(self._state_path)
        except OSError as exc:
            self._log(f"指挥状态写不进去：{exc}")

    def state(self) -> dict:
        """当前指挥权。换了局（pid/base 变了）自动作废。

        作废的只是**部队地址**（旧进程的内存地址毫无意义），「上次接管的
        是哪支军队」这个**名字**跟着存档走，不作废——留在 `last_claim` 里，
        给 `reclaim()` 用：用户重开游戏后说「画前线」「进攻」，
        不该被反问一遍「把哪个集团军交给我」。
        """
        st = self._read_state()
        if not st:
            return {}
        try:
            pid, base = int(st.get("pid") or 0), int(st.get("base") or 0)
            ag = self._live.connect()
            try:
                # 0.15.4：换局戳——pid/base 变了算换局；同一进程里换了存档
                # （局唯一 ID 变）也算换局。换局时部队地址全废；「上次接管
                # 名」只在**同一局**才留（0.13.1 的便利只对同一局成立），
                # 换了局连它一起清——用户预期：进新游戏账本就是空的。
                changed = (ag.pid != pid or ag.base != base)
                cur_seed = 0
                try:
                    gs = ag.q(ag.base + 0x2ED6878)
                    cur_seed = ag.q(gs + 0x798) if gs else 0
                except Exception:  # noqa: BLE001
                    cur_seed = 0
                old_seed = int(st.get("seed") or 0)
                seed_changed = (bool(old_seed) and bool(cur_seed)
                                and old_seed != cur_seed)
                if "seed" not in st and (st.get("ids") or st.get("last_claim")):
                    # 0.15.4 迁移：旧格式账本（没有换局戳的）一律视为过期——
                    # 用户明确反馈「进新游戏接管表不该有 75 个师」。清一次，
                    # 之后 claim() 写的新账本都带戳。
                    self._write_state({})
                    return {}
                if changed or seed_changed:
                    keep = ({"last_claim": st["last_claim"]}
                            if st.get("last_claim") and not seed_changed
                            else {})
                    self._write_state(keep)
                    return {}
            finally:
                ag.close()
        except Exception:  # noqa: BLE001 游戏没开：状态留着，但标记离线
            return st
        return st

    def claim(self, army_name: str, player_addr: int) -> dict:
        """接管一个集团军。返回接管到的师（含现在位置）。"""
        found = self.find_group(army_name) or self.find_army(army_name)
        if found is None:
            raise CommandError(
                "no_army",
                f"没找到「{army_name}」这个集团军。",
                "把候选念给用户：" + "、".join(self.candidates()) if self.candidates()
                else "存档编组还没解析出来，等一下再试，或者直接说「所有师」。",
            )
        name, info = found
        ids = list(info["ids"])
        units = self._live.units_by_id(player_addr, ids)
        if not units:
            raise CommandError(
                "no_units",
                f"「{name}」名册上有 {len(ids)} 个师，但内存里一个都没对上——"
                "多半是内存偏移变了或这局还没读到部队。",
                "先让用户确认游戏在地图界面，再试一次；**绝对不要**瞎调兵。",
            )
        ag = self._live.connect()
        try:
            try:
                gs = ag.q(ag.base + 0x2ED6878)
                cur_seed = ag.q(gs + 0x798) if gs else 0
            except Exception:  # noqa: BLE001
                cur_seed = 0
            st = {
                "pid": ag.pid, "base": ag.base,
                "seed": cur_seed,
                "army": name, "army_id": info.get("army_id"),
                "ids": [u["uid"] for u in units],
                "named_count": len(ids),
                "since": time.time(),
                # 接管那一刻的位置：交回时用得上，也用来做冲突检测的基线
                "origin": {str(u["uid"]): int(u["prov"]) for u in units},
                "plan": {"front": [], "targets": [], "holds": []},
                # 名字跟着存档走：换局作废地址时留着它，reclaim() 靠它自动认领
                "last_claim": {"army": name, "at": time.time()},
            }
        finally:
            ag.close()
        self._write_state(st)
        return {"army": name, "units": units, "state": st}

    def reclaim(self, player_addr: int) -> dict | None:
        """换局后自动重新认领上次接管的集团军。

        换局（pid/base 变）时部队地址必须作废，但「上次接管的是哪支军队」
        这个**名字**跟着存档走，不作废。用户重开游戏后说「画前线」「进攻」，
        如果还得先答一遍「把哪个集团军交给我」，他那句令就断了——
        所以这里拿 `last_claim` 自动认领一次。认不上（换了存档、换了国家、
        名册还没解析出来）就返回 None，让上层照旧反问，**绝不硬猜**。
        """
        last = (self._read_state().get("last_claim") or {})
        name = str(last.get("army") or "")
        if not name:
            return None
        try:
            res = self.claim(name, player_addr)
        except CommandError as exc:
            self._log(f"自动重新认领失败（{name}）：{exc}")
            return None
        except Exception as exc:  # noqa: BLE001 认领失败不能炸整条令
            self._log(f"自动重新认领异常（{name}）：{type(exc).__name__}: {exc}")
            return None
        self._log(f"自动重新认领：{name}（{len(res.get('units') or [])} 个师）")
        return res

    def plan_state(self, player_addr: int) -> dict:
        """读接管部队的**集团军作战计划状态**（纯只读）。

        0.9.16 逆出来的链路：`CArmy+0xA0 → COrdersGroup`，组内
        `+0x170 execution_type`（0=待命，其余=正在执行某个计划）、
        `+0x174 cohesion_type`、`+0x040 motorization_level`、
        `+0x060/0x064` 成员容量与实际师数、`+0x140` 内联番号。
        这几项都用 20 个集团军与存档逐字段全等验证过（见 §10.23）。
        """
        st = self._read_state()
        if not st:
            return {}
        out = {"army": st.get("army")}
        try:
            obs = self.observe(player_addr)
            units = obs["units"]
            out["units"] = len(units)
            if not units:
                return out
            ag = self._live.connect()
            try:
                addr = int(units[0]["addr"])
                g = struct.unpack("<Q", ag.read(addr + OFF_GROUP_PTR, 8))[0]
                if not g:
                    out["group"] = 0
                    out["note"] = "这支部队不在任何集团军里"
                    return out
                out["group"] = g
                out["exec"] = struct.unpack("<i", ag.read(g + OFF_GROUP_EXEC, 4))[0]
                out["exec_name"] = EXEC_NAMES.get(out["exec"], f"类型{out['exec']}")
                out["cohesion"] = struct.unpack("<i", ag.read(g + OFF_GROUP_COHESION, 4))[0]
                out["motor"] = struct.unpack("<i", ag.read(g + OFF_GROUP_MOTOR, 4))[0]
                out["cap"] = struct.unpack("<i", ag.read(g + OFF_GROUP_CAP, 4))[0]
                out["size"] = struct.unpack("<i", ag.read(g + OFF_GROUP_SIZE, 4))[0]
                out["theatre"] = struct.unpack("<Q", ag.read(g + OFF_GROUP_THEATRE, 8))[0]
                raw = ag.read(g + OFF_GROUP_NAME, 64)
                nm = raw.split(b"\x00")[0]
                try:
                    out["name"] = nm.decode("utf-8", "replace")
                except Exception:  # noqa: BLE001
                    out["name"] = ""
            finally:
                ag.close()
        except Exception as exc:  # noqa: BLE001 读计划状态失败不能影响指挥
            out["error"] = f"{type(exc).__name__}: {exc}"
        return out

    def reset_ledger(self) -> None:
        """0.15.11：清空接管账本（插件重启即重载——账本是一次性的）。

        用户产品决策（2026-12-02）：每次重启插件/宿主，接管表都从空开始，
        师的指挥权不跨会话延续。 """
        self._write_state({})
        self._log("接管账本已清空（重启初始化）")

    def release(self, restore: bool = False, player_addr: int = 0) -> dict:
        """交回指挥权。restore=True 时把师调回接管时记下的原省。"""
        st = self._read_state()
        if not st:
            return {"released": False, "reason": "现在没有接管任何部队"}
        out = {"released": True, "army": st.get("army"), "restored": 0, "failed": 0}
        if restore and player_addr:
            origin = st.get("origin") or {}
            units = self._live.units_by_id(player_addr, [int(k) for k in origin])
            by_id = {u["uid"]: u for u in units}
            for uid_s, prov in origin.items():
                u = by_id.get(int(uid_s))
                if u is None:
                    out["failed"] += 1
                    continue
                if int(u["prov"]) == int(prov):
                    continue
                try:
                    self._live.move_many(player_addr, [u["addr"]], int(prov),
                                         replace=True)
                    out["restored"] += 1
                except Exception:  # noqa: BLE001
                    out["failed"] += 1
        self._write_state({})
        return out

    # ── 目标 / 计划 ───────────────────────────

    def save_plan(self, plan: dict) -> dict:
        st = self._read_state()
        if not st:
            raise CommandError("not_claimed", "现在没接管部队，没法下计划。")
        st["plan"] = plan
        st["plan_at"] = time.time()
        self._write_state(st)
        return st

    def plan(self) -> dict:
        return (self._read_state().get("plan") or {})

    # ── 观察：接管部队现在什么样 ──────────────────

    def observe(self, player_addr: int, player_short: str = "") -> dict:
        """读接管部队的实时状态 + 分布表 + 邻接。只读，0.3 秒级。"""
        st = self._read_state()
        if not st:
            raise CommandError("not_claimed", "现在没接管任何部队。")
        ids = [int(i) for i in st.get("ids") or []]
        if not ids:
            raise CommandError("not_claimed", "接管状态里没有师，重新接管一次。")
        units = self._live.units_by_id(player_addr, ids)
        if not units:
            # 名单一个都对不上：多半是换了存档/换了国家（uid 是存档级的，
            # 同一份存档重开游戏它们仍然有效，所以那种情况走不到这里），
            # 但部队还没读出来时也会是空——话要两说，不能咬死"换档了"。
            # 必须报 not_claimed 让上层走 reclaim 自动认领（认领是按当前
            # 存档名册重新解析的，名单错它自然认不上），**不能**静默
            # 返回空——静默空的下场是「进攻」得到一句"周围没有别人家的
            # 师"，用户以为部队蒸发了（0.13.1 真机模拟换存档踩到）。
            raise CommandError(
                "not_claimed",
                f"接管名单上的 {len(ids)} 个师这局一个都对不上了——"
                "八成是换了存档（部队还没读出来也会这样）。",
                "重新接管一次。")
        age, dist = self._live.peek_dist(max_age=300)
        if not dist:
            # 0.9.16：分布表冷的时候现扫一次兜底。不这么做的话，玩家问
            # 「能打哪」会得到一个错的答案——"周围没有口子"（其实是没数据）。
            # 哨兵平时每 90 秒养一次表，这条路只在刚开局/哨兵卡住时走。
            try:
                dist = self._live.units_by_prov(ttl=120)
                age = 0.0
            except Exception as exc:  # noqa: BLE001 扫不动就照实说没数据
                dist = {}
                age = -1.0
                self._log(f"分布表现扫失败：{type(exc).__name__}: {exc}")
        rows = self._live.peek_named(max_age=900)
        addr_short = {int(r["addr"]): str(r["short"])
                      for r in rows if r.get("addr") and r.get("short")}
        # 名字表是 900 秒 TTL 的全服扫描，冷的时候只能报「国家@0x27878a120f0」。
        # 接邻的外国就两三个，按地址直接读几十毫秒——用户要听见"波兰"，
        # 不是一串十六进制。只在有分布表时补，且最多补 12 个（别为了一次
        # 简报把全服的兵都读一遍名字）。
        if dist:
            unknown: dict[int, int] = {}
            for slot in dist.values():
                for a, c in (slot or {}).items():
                    a = int(a)
                    if a not in addr_short:
                        unknown[a] = unknown.get(a, 0) + int(c or 0)
            if unknown:
                take = [a for a, _n in sorted(unknown.items(),
                                              key=lambda kv: -kv[1])[:12]]
                try:
                    addr_short.update(self._live.short_of_addrs(take))
                except Exception as exc:  # noqa: BLE001 读不到就继续用地址兜底
                    self._log(f"国名补读失败（{type(exc).__name__}: {exc}）")
        return {
            "state": st, "units": units, "dist": dist,
            "addr_short": addr_short, "dist_age": age,
            "adj": self._live.adjacency(),
        }

    def assess(self, player_addr: int, player_short: str = "",
               want: int = 5, enemies: set[str] | None = None,
               allies: set[str] | None = None) -> dict:
        """找弱点：接管部队的邻省里，谁在守、值不值得推。**只读，不下命令。**

        `enemies` / `allies` 是 warscope 认出来的交战双方短名集合。
        0.9.16 起**不再拿"有没有敌对国名单"当硬闸**：HOI4 引擎层面不允许对
        盟友开火（也不需要宣战），所以"师开进盟友省"最多是驻防，不会造成
        误伤。名单只用来**标注**这一处是敌方还是友方，不决定能不能推。
        """
        obs = self.observe(player_addr, player_short)
        units, dist, adj = obs["units"], obs["dist"], obs["adj"]
        addr_short = obs["addr_short"]
        mine_provs = {int(u["prov"]) for u in units}
        short_of = lambda a: addr_short.get(int(a), "")
        is_mine = lambda a: player_short and short_of(a) == player_short
        hostile = {str(e) for e in (enemies or ()) if e}
        friend = {str(a) for a in (allies or ()) if a}

        # 我方在每省的师数
        mine_at: dict[int, int] = {}
        for u in units:
            mine_at[int(u["prov"])] = mine_at.get(int(u["prov"]), 0) + 1

        # 前沿：邻接我方师的省，里面有别人家的兵
        frontier: dict[int, dict] = {}
        for p in mine_provs:
            for n in adj.get(p, ()) or ():
                n = int(n)
                if n in mine_provs:
                    continue
                slot = dist.get(n) or {}
                foreign = {a: c for a, c in slot.items() if not is_mine(a)}
                if not foreign:
                    continue
                row = frontier.setdefault(n, {"foreign": {}, "near": 0,
                                              "allies": {}})
                for a, c in foreign.items():
                    nm = short_of(a) or f"国家@{int(a):#x}"
                    # 盟友只记一笔，不当作进攻目标（引擎也不会让你打）
                    if friend and nm in friend and nm not in hostile:
                        row["allies"][nm] = row["allies"].get(nm, 0) + c
                        continue
                    row["foreign"][nm] = row["foreign"].get(nm, 0) + c
                # 我方在 n 的邻省有几个师（能马上压上去的）
                near = 0
                for nn in adj.get(n, ()) or ():
                    near += mine_at.get(int(nn), 0)
                row["near"] = max(row["near"], near)

        scored = []
        for p, row in frontier.items():
            enemies_n = sum(row["foreign"].values())
            if not enemies_n:
                continue          # 只有盟友守着，不算目标
            # 弱点分：我方压上去的师 - 2×守军。守军少、我能压的师多 → 分高
            score = row["near"] - 2 * enemies_n
            scored.append({
                "prov": p, "score": score, "enemies": enemies_n,
                "near": row["near"], "who": row["foreign"],
                "allies_near": row["allies"],
            })
        scored.sort(key=lambda r: (-r["score"], r["enemies"]))
        return {
            "army": obs["state"].get("army"),
            "units": len(units),
            "provs": sorted(mine_provs),
            "dist_age": obs["dist_age"],
            "targets": scored[:want],
            "frontier": len(scored),
            # 0.9.16：有目标就能推；敌对名单只影响"打谁"的标注
            "auto_ok": bool(scored),
            "enemies": sorted(hostile),
            "allies": sorted(friend),
        }

    # ── 行动 ─────────────────────────────────

    def brief(self, player_addr: int, player_short: str = "") -> dict:
        """战况简报：**只陈述事实**——不给分数、不排序、不建议（M4' 铁律）。

        为什么要这么小心：0.9.17 之前这里有个 `score = near - 2*enemies`，
        那是代码在替她做战术判断。用户要她自己学打仗，所以这一层只许输出
        "哪里有什么、我手上能调多少、目标够不够得着"，判断留给她。
        `front` 按省号升序排列（客观顺序，不代表优先级）。
        """
        obs = self.observe(player_addr, player_short)
        units, dist, adj = obs["units"], obs["dist"], obs["adj"]
        addr_short = obs["addr_short"]
        # 0.9.18 修：判断"这是不是我方"必须按**国籍**，不能按"在不在接管
        # 名单里"——接管名单只有这一支部队的师，本国别处的师会被错算成敌军
        # （真机出现过"德国 42 个师"当敌人的乌龙）。用 addr_short 这张
        # "地址 → 国家短名"表，跟 assess 一直是同一套判据。
        # 0.9.22 修：player_addr 无条件算自己人——addr_short 是 900 秒 TTL 的
        # 缓存，冷的时候是空的，那时"不是我的全算敌人"会把每个有兵的省都判成
        # 交火，`free` 恒空，命令永远下不出去。player_addr 是调用方给的，稳。
        mine_all = {int(player_addr)}
        mine_all |= {int(a) for a, s in addr_short.items()
                     if player_short and s == player_short}
        enemy_names = self._live.enemy_names()
        mine = {int(u["uid"]) for u in units}

        pos: dict[int, int] = {}
        for u in units:
            pos[int(u["prov"])] = pos.get(int(u["prov"]), 0) + 1
        my_provs = set(pos)
        # 正在交火的省：本省有**敌国**的兵。盟友/仆从同驻不算（1939 德国+斯洛伐克）
        fighting = {p for p in my_provs
                    if any(enemy_names and addr_short.get(int(a)) in enemy_names
                           for a in (dist.get(p) or {}))}

        def reach(t: int) -> int:
            """从我的邻省能压到 t 的师数（按国籍算，含没接管的友邻部队）。"""
            n = 0
            for nb in adj.get(t) or ():
                for a, c in (dist.get(int(nb)) or {}).items():
                    if int(a) in mine_all:
                        n += c
            return n

        front = []
        for p in my_provs:
            for nb in adj.get(p) or ():
                slot = dist.get(int(nb)) or {}
                if any(int(a) not in mine_all for a in slot):
                    front.append(p)
                    break
        front.sort()
        rows = []
        for t in front:
            enemy: dict[str, int] = {}
            for nb in adj.get(t) or ():
                for a, c in (dist.get(int(nb)) or {}).items():
                    a = int(a)
                    if a in mine_all:
                        continue
                    nm = addr_short.get(a) or f"国家@{a:#x}"
                    enemy[nm] = enemy.get(nm, 0) + c
            # 本省里如果有别人家的兵，那是正在打，也要报
            for a, c in (dist.get(t) or {}).items():
                a = int(a)
                if a in mine_all:
                    continue
                nm = addr_short.get(a) or f"国家@{a:#x}"
                enemy[nm] = enemy.get(nm, 0) + c
            rows.append({
                "prov": t,
                "mine_here": pos.get(t, 0),
                "enemy": enemy,
                "enemy_total": sum(enemy.values()),
                "reach": reach(t),
                "at_war_here": t in fighting,
            })

        st = self._read_state() or {}
        out = {
            "army": st.get("army"),
            "units": len(units),
            "at": time.time(),
            "pos": dict(sorted(pos.items())),
            "front": rows,
            "rear": {p: n for p, n in sorted(pos.items()) if p not in set(front)},
            "front_provs": front,
            "no_data": not dist,
            # M4c：上几道令现在怎么样了（她看不见这个就等于永远在盲下命令）
            "aftermath": self.aftermath(player_addr, player_short, obs=obs),
            # 明确留空：这一层永远不填"建议"
            "advice": None,
        }
        try:
            ps = self.plan_state(player_addr)
            out["exec"] = ps.get("exec")
            out["exec_name"] = ps.get("exec_name")
        except Exception:  # noqa: BLE001 计划状态读不到不影响简报
            out["exec"] = None
        return out

    def aftermath(self, player_addr: int, player_short: str = "",
                  limit: int = 6, obs: dict | None = None) -> list[dict]:
        """复盘：**她之前下的令，现在怎么样了**（M4c）。

        每条令都记着"哪些师、去哪个省、什么时候下的"。这里回去看这些师此刻
        在哪：到了 / 还在路上 / 被别的事调走了 / 找不到了（被打散）。
        只陈述结果，不打分、不说"你错了"——她要自己从结果里学，这也是
        "把脑子还给她"的一部分：不给结论，给她看得见的因果。
        """
        st = self._read_state() or {}
        issued = list((st.get("plan") or {}).get("issued") or [])[-limit:]
        if not issued:
            return []
        if obs is None:
            obs = self.observe(player_addr)
        by_addr = {int(u["addr"]): u for u in obs["units"]}
        now = time.time()
        out = []
        for rec in issued:
            dst = int(rec["dst"])
            addrs = [int(a) for a in rec.get("addrs") or []]
            org = {int(k): int(v) for k, v in (rec.get("origin") or {}).items()}
            arrived = moving = elsewhere = gone = stayed = 0
            where: dict[int, int] = {}
            for a in addrs:
                u = by_addr.get(a)
                if not u:
                    gone += 1          # 师没了：被打散、被歼灭，或已经改编制
                    continue
                p = int(u["prov"])
                t = int(u["target"] or 0)
                route = [int(x) for x in (u.get("path") or [])]
                if p == dst:
                    arrived += 1       # 到了
                elif t == dst or (route and route[-1] == dst):
                    moving += 1        # 还在路上
                elif org and p == org.get(a):
                    stayed += 1        # 一步没动：引擎根本没接这条令
                else:
                    elsewhere += 1     # 被调走了（玩家手动 / 被别的令顶掉）
                    where[p] = where.get(p, 0) + 1
            at = float(rec.get("at") or 0)
            out.append({
                "dst": dst,
                "n": len(addrs),
                "at": at,
                "ago": max(0.0, now - at) if at else 0.0,
                "arrived": arrived,
                "moving": moving,
                "stayed": stayed,
                "elsewhere": elsewhere,
                "gone": gone,
                "where": dict(sorted(where.items())),
            })
        return out

    # ── 师的句柄：她怎么点名某一个师 ────────────────

    def unit_names(self) -> dict[int, str]:
        """uid → 存档里的中文番号。见 `load_unit_names`。"""
        return load_unit_names(self._dir)

    def pick_units(self, spec: str, units: list[dict]) -> dict:
        """把她写的「哪几个师」解析成名单里的师。见 `pick_from`。"""
        return pick_from(spec, units, self.unit_names())

    # ── 接管表（可编辑名单，0.14.1）───────────────
    # 用户的原话：「接管表是之前做的，你现在改成接管表让她可以自己改，
    # 根据我所说往里面添加部队」。所以接管不再绑定"某个集团军"，而是一份
    # 可增删的师名单：说「把第3装甲师加进来」就加，说「把第5师移出去」就移。

    def roster(self) -> dict:
        st = self._read_state()
        return {"army": st.get("army") or "接管表",
                "ids": [int(i) for i in st.get("ids") or []]}

    def roster_add(self, player_addr: int, spec: str) -> dict:
        """按番号/兵种/地名往接管表里加师（全师表里找，认不出就如实拒）。"""
        spec = (spec or "").strip()
        if not spec:
            raise CommandError("bad_input", "加哪几个师？说番号、兵种或地名。")
        all_units = self._live.units(player_addr)
        picked = self.pick_units(spec, all_units)
        if not picked["units"]:
            raise CommandError("no_such_unit",
                               f"「{spec}」一个师都没认出来。",
                               "写番号（第3装甲师）、兵种（装甲/山地）或地名。")
        st = self._read_state()
        if not st:
            ag = self._live.connect()
            try:
                st = {"pid": ag.pid, "base": ag.base, "army": "接管表",
                      "origin": {}, "plan": {}, "since": time.time()}
            finally:
                ag.close()
        ids = {int(i) for i in st.get("ids") or []}
        new = [u for u in picked["units"] if int(u["uid"]) not in ids]
        ids |= {int(u["uid"]) for u in new}
        st.update({"ids": sorted(ids), "named_count": len(ids),
                   "army": st.get("army") or "接管表"})
        self._write_state(st)
        return {"added": len(new), "total": len(ids), "units": new}

    def roster_add_army(self, army_name: str, player_addr: int) -> dict:
        """按**集团军/集团军群名**把整支名册并进接管表（不覆盖已有的）。"""
        found = self.find_group(army_name) or self.find_army(army_name)
        if found is None:
            raise CommandError("no_army", f"没找到「{army_name}」这个集团军。",
                               "候选：" + "、".join(self.candidates() or [])[:200])
        name, info = found
        st = self._read_state()
        if not st:
            ag = self._live.connect()
            try:
                st = {"pid": ag.pid, "base": ag.base, "army": "接管表",
                      "origin": {}, "plan": {}, "since": time.time()}
            finally:
                ag.close()
        ids = {int(i) for i in st.get("ids") or []}
        before = len(ids)
        ids |= {int(i) for i in info["ids"]}
        st.update({"ids": sorted(ids), "named_count": len(ids),
                   "army": st.get("army") or "接管表"})
        self._write_state(st)
        return {"added": len(ids) - before, "total": len(ids), "army": name}

    def roster_remove(self, spec: str) -> dict:
        st = self._read_state()
        ids = [int(i) for i in st.get("ids") or []]
        if not ids:
            raise CommandError("not_claimed", "接管表是空的，没什么可移出的。")
        spec = (spec or "").strip()
        if not spec:
            raise CommandError("bad_input", "移出哪几个师？说番号/兵种/uid。")
        picked = self.pick_units(spec, [{"uid": i, "addr": 0, "prov": 0}
                                        for i in ids])
        gone = {int(u["uid"]) for u in picked["units"]}
        if not gone:
            raise CommandError("no_such_unit", f"接管表里没有「{spec}」。")
        keep = [i for i in ids if i not in gone]
        st.update({"ids": keep, "named_count": len(keep)})
        self._write_state(st)
        return {"removed": len(gone), "total": len(keep)}

    def hold(self, player_addr: int, line_provs: list[int],
             max_units: int = 3, dry_run: bool = True,
             player_short: str = "", units: str = "") -> dict:
        """守她点名的那条线（M4'）：**守哪些省她定，怎么摆按引擎规则**。

        `line_provs` 是她从简报里挑的省号。代码不替她挑、不替她判断该不该
        守——只检查"够不够得着"，然后按 `_quotas` 的引擎规则把兵摆过去。

        `units` 是**她点名要派去守这条线的那几个师**（见 `pick_units` 的写法）。
        给了就只动这几个，别处的接管部队一个都不碰——这是"点谁守哪里"的那只手。
        不给就用全部接管部队（旧行为）。
        """
        if not line_provs:
            raise CommandError("bad_input", "要守的那条线一个省都没有。")
        return self._fill(player_addr, player_short, [int(p) for p in line_provs],
                          max_units=max_units, dry_run=dry_run, what="守线",
                          only_units=units)

    def front(self, player_addr: int) -> dict:
        """前线省列表（我方控制且挨着交战国）。返回 `{"provs": [...], "why": ...}`。

        **不抢全服扫描**：控制图由版图哨兵每 ~85 秒在后台养一次，这里只读缓存。
        直接扫一次要 14~19 秒，还会跟哨兵抢 DLL 的全局命令锁，一撞就超时
        （`str(TimeoutError)` 是空串，用户只会看到一片空白）。

        `why` 把"算不出来"的两种原因分开——0.9.23 之前只会笼统说"还没认出跟谁在打"，
        真机上其实是**控制图被工具查询挤掉了**，说错了原因会让人往错的方向查：

        - `no_enemy`：warscope 还没认出交战国（先读一次前线就能解决）
        - `map_cold`：控制图正在被后台重扫，这一刻读不到（等十几秒）
        - `""`：正常
        """
        ag = self._live.connect()
        try:
            out = self._live.front_provinces(ag, player_addr, allow_scan=False)
            if out:
                return {"provs": out, "why": ""}
            if not self._live.enemy_names():
                try:
                    self._live.frontline(player_addr)
                except Exception as exc:  # noqa: BLE001 认不出来就如实报空
                    self._log(f"读前线失败（为了认交战国）："
                              f"{type(exc).__name__}: {exc}")
                out = self._live.front_provinces(ag, player_addr,
                                                 allow_scan=False)
                if out:
                    return {"provs": out, "why": ""}
                if not self._live.enemy_names():
                    return {"provs": [], "why": "no_enemy"}
            # 交战国已经认出来了，那算不出来只能是控制图这一会儿是空的
            return {"provs": [], "why": "map_cold"}
        finally:
            ag.close()

    # ── 「画前线」「进攻」这两个口令（0.13.0）────────────

    def _ally_names(self) -> set[str]:
        """盟国短名。优先用存档里的阵营名单，读不到就用空的。"""
        try:
            return set(self._live._friendly_names())
        except Exception:  # noqa: BLE001 友邦读不到只是少一层过滤，不该拦住动作
            return set()

    def contact(self, player_addr: int, player_short: str = "") -> dict:
        """**接邻关系**：我的师站在哪些省、那些省挨着哪些别人家的师。

        为什么不用 `front()`：那条路要先认出"交战国"，而交战国是从**正在
        打的陆战**里反推的（warscope）。战线一安静——比如刚读档、还没开打、
        或者刚推进完在整补——它就一个敌人也认不出来，于是「画前线」得到
        "还没认出跟谁在打"、「进攻」得到"往哪推你自己定"。用户要的是
        一声令下就动，不能卡在"没人开火所以不知道敌人是谁"上。

        这里换一个**不需要交战国**的判据：**别人家的师站在我旁边的省里**。
        挨着外国部队的地方就是要摆兵的地方，跟有没有交火无关；是不是
        盟友另外标出来（存档里的阵营名单），标成盟友的不当进攻目标。

        返回：
            units       接管的师（含 prov / addr / uid）
            mine_provs  {省: 我在这个省几个师}
            front_provs 接邻外国部队的**我方**省（这就是"前线"）
            targets     [{"prov","from","who","enemy","ally"}]  外国省
            dist_ok     分布表在不在（不在就没法算，别硬猜）
            reason      算不出来时的一句话原因
        """
        obs = self.observe(player_addr, player_short)
        units, dist, adj = obs["units"], obs["dist"], obs["adj"]
        addr_short = dict(obs["addr_short"])
        army = obs["state"].get("army")

        if not dist:
            # 冷启动（刚重载、刚开游戏）时分布表是空的。这一句是用户亲口
            # 下的令，值得等那一次全服扫描——不然它永远等不到：工具一调，
            # `units_by_prov` 的"让位"检查就让扫描收手，于是每次问都是空的。
            try:
                dist = self._live.units_by_prov(ttl=120, force=True)
            except Exception as exc:  # noqa: BLE001 扫不动就照实说没数据
                self._log(f"接邻关系现扫失败（{type(exc).__name__}: {exc}）")
                dist = {}
        if not dist:
            return {"units": units, "mine_provs": {}, "front_provs": [],
                    "targets": [], "dist_ok": False, "army": army,
                    "reason": "全服部队分布表这会儿是空的（后台正在重扫），"
                              "十几秒后再说一次。"}

        mine_all = {int(player_addr)}
        mine_all |= {int(a) for a, s in addr_short.items()
                     if player_short and s == player_short}

        # 名字表冷的时候只能报「国家@0x…」。接邻的外国就两三个，按地址
        # 直接读比扫全服便宜得多——用户要能听见"波兰"，不是一串十六进制。
        no_name = {int(a) for slot in dist.values() for a in slot
                   if int(a) not in addr_short and int(a) not in mine_all}
        if no_name:
            try:
                addr_short.update(self._live.short_of_addrs(sorted(no_name)))
            except Exception as exc:  # noqa: BLE001 读不到就继续用地址兜底
                self._log(f"接邻国名补读失败（{type(exc).__name__}: {exc}）")

        enemies = {str(x) for x in (self._live.enemy_names() or ()) if x}
        allies = self._ally_names()

        pos: dict[int, int] = {}
        for u in units:
            p = int(u["prov"])
            pos[p] = pos.get(p, 0) + 1
        my_provs = set(pos)

        front: set[int] = set()
        targets: dict[int, dict] = {}
        for p in my_provs:
            for nb in adj.get(p) or ():
                nb = int(nb)
                if nb in my_provs:          # 自己家的省，不是接邻
                    continue
                slot = dist.get(nb) or {}
                foreign = {int(a): int(c) for a, c in slot.items()
                           if int(a) not in mine_all and int(c) > 0}
                if not foreign:
                    continue
                front.add(p)
                row = targets.setdefault(nb, {"prov": nb, "from": [],
                                              "who": {}, "enemy": False,
                                              "ally": False})
                if p not in row["from"]:
                    row["from"].append(p)
                for a, c in foreign.items():
                    nm = addr_short.get(a) or f"国家@{a:#x}"
                    row["who"][nm] = row["who"].get(nm, 0) + c
        for nb, row in targets.items():
            row["from"].sort()
            names = set(row["who"])
            row["enemy"] = bool(enemies and names & enemies)
            row["ally"] = bool(allies and names and names <= allies)
        return {"units": units, "mine_provs": dict(sorted(pos.items())),
                "front_provs": sorted(front),
                "targets": [targets[k] for k in sorted(targets)],
                "dist_ok": True, "army": army, "reason": "",
                "enemies_known": sorted(enemies),
                "allies": sorted(allies)}

    def draw_front(self, player_addr: int, player_short: str = "",
                   max_units: int = 0, dry_run: bool = False,
                   only_units: str = "") -> dict:
        """**画前线**：把接管的部队铺到接邻外国部队的那一条线上。

        "画"这个字落在这里是**摆兵**，不是只报一份清单：玩家在游戏里画一条
        前线，效果就是这条线上的每个省都有人；这里做的是同一件事，用内存
        直接下移动令，不碰鼠标、不抢前台。

        哪些省是"线"由 `contact()` 机械算出来（接邻外国部队的我方省），
        每省摆几个按引擎规则（`_fill` / `_quotas`）。
        """
        c = self.contact(player_addr, player_short)
        if not c["dist_ok"]:
            raise CommandError("no_data", c["reason"],
                               "过十几秒重试；别在这时候替她编一条线出来。")
        front = list(c["front_provs"])
        if not front:
            raise CommandError(
                "no_contact",
                f"{c['army'] or '这支部队'}周围没有别的国家的部队，"
                f"没有接邻的地方可以画线"
                f"（它现在在 {len(c['mine_provs'])} 个省里，都不挨着外国兵）。",
                "让部队先开到边境，或者把接管换成靠前的那支部队。")
        cap = max(3, min(len(front), 60))
        if max_units:
            cap = max(1, min(cap, int(max_units)))
        r = self.hold(player_addr, front, max_units=cap, dry_run=dry_run,
                      player_short=player_short, units=only_units)
        r["front_provs"] = front
        r["targets"] = c["targets"]
        return r

    def attack_wide(self, player_addr: int, player_short: str = "",
                    max_units: int = 0, dry_run: bool = False,
                    only_units: str = "") -> dict:
        """**进攻**：接邻的外国省，全线一起压上去。

        和 `advance` 的区别是**目标不用点名**：`advance` 要一格省号，
        `offensive` 要一个终点；用户喊一句"进攻"时手上没有省号，而
        "等他先去查省号"这条路，真机上就是连问三遍"要打哪里"。
        这里把"挨着我们、又不是盟友"的外国省全算一遍，一起下令。

        三条硬规矩（和 `advance` 一致，不另立一套）：
        1. 只动**接管的师**，本国别处的师一个不碰；
        2. 每个出发省留 1 个师守家（只剩 1 个的省照派，不然它永远不动）；
        3. 一个师只接一道令——同一条令不能把它同时派去两个省。

        目的地是不是自己的地盘，由 `_apply` → `move_many` 当场读控制者判定：
        不是我们的，就是**进攻**，引擎收令但要宣战之后才会真开进去——
        这一句必须如实带给用户，不然他会以为命令丢了。
        """
        st = self._read_state()
        if not st:
            return {"active": False}
        c = self.contact(player_addr, player_short)
        if not c["dist_ok"]:
            raise CommandError("no_data", c["reason"],
                               "过十几秒重试；别在这时候替她编一个目标出来。")
        if not c["targets"]:
            raise CommandError(
                "no_contact",
                f"{c['army'] or '这支部队'}周围没有别的国家的部队，没有可打的地方。",
                "先把部队往前开，或者换一支靠前的部队。")

        usable = [t for t in c["targets"] if not t["ally"]]
        skipped_ally = [t for t in c["targets"] if t["ally"]]
        if not usable:
            names = "、".join(sorted({n for t in skipped_ally for n in t["who"]}))
            raise CommandError(
                "only_allies",
                f"接邻的只有盟友（{names}）的部队，那不是能打的地方。",
                "别对盟友开火；要打先让用户指明目标省。")

        pool = list(c["units"])
        if (only_units or "").strip():
            picked = self.pick_units(only_units, pool)
            if not picked["units"]:
                raise CommandError(
                    "no_such_unit",
                    f"你说的那几个师我一个都没认出来：「{only_units}」。",
                    "写番号（第3山地师）、兵种（装甲/山地）或 uid 都行。")
            pool = picked["units"]

        by_prov: dict[int, list[dict]] = {}
        for u in pool:
            by_prov.setdefault(int(u["prov"]), []).append(u)

        used: set[int] = set()
        used_uids: set[int] = set()
        # 每个出发省「一共能派出几个」：n-1（留 1 个守家）；只有 1 个的省照派，
        # 否则它永远不动。按省记账，不是按格记账——同一个省挨着两个目标时，
        # 两边加起来的出兵数不能超过这个额度，不然留的那个守家师会被下一格
        # 顺手带走（真机就是"每省留 1 个"变成了"每格留 1 个"）。
        quota: dict[int, int] = {}
        for p, us in by_prov.items():
            quota[p] = len(us) - 1 if len(us) > 1 else 1
        rows: list[dict] = []
        plan: list[dict] = []
        # 一句「进攻」最多推几个省：每一格都要单独算一遍路线，十格以上就会
        # 把宿主的 30 秒看门狗撞穿。先按"我这边的师挨得最多"排，压那些
        # 真有兵对着的格子；剩下的下一句令接着推（`left_over` 会说出来）。
        usable.sort(key=lambda t: (-len(t["from"]),
                                   -sum((t.get("who") or {}).values()),
                                   int(t["prov"])))
        for t in usable:
            if len(rows) >= MAX_TARGETS_PER_ATTACK:
                break
            addrs: list[int] = []
            origin: dict[int, int] = {}
            for p in t["from"]:
                if quota.get(p, 0) <= 0:
                    continue
                here = [u for u in by_prov.get(p, [])
                        if int(u["addr"]) not in used]
                if not here:
                    continue
                send = here[:min(len(here), quota[p])]
                for u in send:
                    used.add(int(u["addr"]))
                    used_uids.add(int(u["uid"]))
                    addrs.append(u["addr"])
                    origin[int(u["addr"])] = int(u["prov"])
                quota[p] -= len(send)
            if not addrs:
                continue
            rows.append({"dst": int(t["prov"]), "addrs": addrs,
                         "origin": origin})
            plan.append({"prov": int(t["prov"]), "units": len(addrs),
                         "who": t["who"], "enemy": t["enemy"]})
            if max_units and len(used) >= int(max_units):
                break

        n_units = sum(p["units"] for p in plan)
        out = {"active": True, "army": c["army"], "targets": plan,
               "units": n_units, "dry_run": dry_run,
               "skipped_ally": [t["prov"] for t in skipped_ally],
               "left_over": max(0, len(usable) - len(rows)),
               "enemies_known": c["enemies_known"], "moved": 0}
        if not rows:
            out["note"] = ("接邻的那些省里，我手上没有能动的师"
                           "（都在别的任务上或者已经派出去了）。")
            return out
        if dry_run:
            out["note"] = (f"试运行：{len(plan)} 个省一起压，出动 {n_units} 个师。")
            return out

        r = self._apply(player_addr, rows, "全线进攻",
                        deadline=time.time() + ATTACK_BUDGET)
        out["moved"] = r["done"]
        out["failed"] = r["failed"]
        out["note"] = r["note"]
        out["deferred"] = r.get("deferred", 0)
        out["dst_owner"] = r.get("dst_owner") or {}
        out["dst_ours"] = r.get("dst_ours") or {}
        if r.get("reasons"):
            out["reasons"] = r["reasons"]

        # 下完令**回读一次**：引擎到底接了几条。
        # `move_many` 的 ok 只代表"这一单发下去了"，不代表师真的会动——
        # 没宣战的时候引擎把令收下、然后什么都不做，真机上看到的就是
        # "说下令成功、部队一动不动"。这里等一拍再读 `target` / `path`：
        # 带着目的地的才算真的接了。宁可多花 0.6 秒，也别给一句假的成功。
        # `units_by_id` 收的是 **uid**（存档编号 / 内存 uid 是同一套），不是地址
        carrying = 0
        try:
            time.sleep(0.6)
            again = self._live.units_by_id(player_addr, sorted(used_uids))
            for u in again:
                dsts = set()
                if int(u.get("target") or 0):
                    dsts.add(int(u["target"]))
                route = [int(x) for x in (u.get("path") or [])]
                if route:
                    dsts.add(route[-1])
                if dsts & {int(row["dst"]) for row in rows}:
                    carrying += 1
        except Exception as exc:  # noqa: BLE001 验不了就如实说没验
            self._log(f"进攻回读失败（{type(exc).__name__}: {exc}）")
            out["verified"] = False
        out["carrying"] = carrying
        out.setdefault("verified", True)
        return out

    def encircle(self, player_addr: int, target: str,
                 player_short: str = "", dry_run: bool = False) -> dict:
        """**包围 <国名>**：查边境 → 就近摊兵到我方这一侧（0.13.4 重做）。

        0.13.3 的两个真机毛病（用户当场指出来）：
        1. 目的地是**目标国境内**的省——没宣战师进不去，22 个师领了令全体
           原地不动；宣了战路径也会斜穿敌国领土；
        2. 分配按名单顺序轮转，地理上瞎的。

        0.13.4 改两条：
        - **落点在我方这一侧**：目的地 = 挨着目标国、控制者是我方/友邦的省
          （`encircle_map` 算位置表）。师站上去就是围住国境线，不进别国。
        - **就近分配 + 可达性**：每个空闲师 BFS（只走我方/友邦控制省）找
          最近的空缺口（`_nearest_gap`）；BFS 到不了边境线的师**不动**，
          如实报够不着。

        摊薄规矩（0.13.5 按用户原话定死，别再改）：
        1. 已经站在边境线上的师**原地不动**——他们已经在自己的防区里，
           「包围」＝在边境画了条前线，线上的兵不挪窝；
        2. 内地的师就近补 1 个到空着的边境位置（谁近谁去，自动填补）；
        3. 富余师优先加倍到**有敌军驻守**的热点位置（一省至多 +2），
           再富余原地留着；
        4. 缺额、够不着的师都**如实报**，不硬凑、不圆场。

        下完令按 **uid** 回读 `units_by_id` 验证引擎真的接了令。
        """
        target = (target or "").strip()
        if not target:
            raise CommandError("bad_input", "包围哪个国家？说个国名。",
                               "比如「包围波兰」。")
        em = self._live.encircle_map(player_addr, target)
        br = em["br"]
        if br.get("pending"):
            raise CommandError("map_pending",
                               str(br.get("note") or "全服版图这会儿扫不动。"),
                               "十几秒后再说一次。")
        if not br.get("ok"):
            raise CommandError(
                "no_such_country",
                str(br.get("note") or f"版图上没有叫「{target}」的国家。"),
                "先问一句谁跟我们接壤，照着名单再点。")
        tname = str(br.get("target") or target)
        positions = dict(em.get("positions") or {})
        if not br.get("rows") or not positions:
            raise CommandError(
                "no_border",
                str(br.get("note") or f"{tname} 跟我们不接壤。"),
                "不接壤就围不了，这话得直说，别硬派。")
        ctrl = em["ctrl"] or {}
        adj = em["adj"] or {}
        pass_cids = em["pass_cids"] or set()

        # ② 我方：接管师名单（not_claimed 由上层自动 reclaim 重试）
        obs = self.observe(player_addr, player_short)
        units = list(obs["units"])
        army = obs["state"].get("army")
        if not units:
            raise CommandError("no_units", "接管的部队一个师都没读到，派不了。",
                               "重新接管一次。")

        bset = set(positions)
        # 语义（0.13.5，用户原话定死）：**「包围 X」＝在跟 X 的边境线上画了
        # 一条前线**——已经在边境线上的师原地不动（它们已经在自己的那段
        # 防区里，把他们调去远处的边境就是乱来）；只有内地的师走过去，
        # 像游戏里那样自动填补空着的防区。
        # 0.13.4 的"每处留 1 人、堆叠的抽去补缺"被用户否掉：那就是
        # 「边境上的部队被调去远处边境」的来源。
        garrison = [u for u in units if int(u["prov"]) in bset]
        covered = {int(u["prov"]) for u in garrison}
        gaps = {p for p in bset if p not in covered}
        hot = {p for p, e in positions.items() if e.get("hot")}
        free = [u for u in units if int(u["prov"]) not in bset]

        # ③ 就近分配：每个空闲师走到最近的空缺口（只走我方/友邦地盘）
        assign: dict[int, list[dict]] = {}
        plan: list[dict] = []
        used_uids: set[int] = set()
        missed: list[int] = []
        filled: set[int] = set()
        n_base = 0
        for u in list(free):
            if len(filled) >= len(gaps):
                break
            g, _d = self._nearest_gap(int(u["prov"]), gaps - filled,
                                      adj, ctrl, pass_cids)
            if g is None:
                missed.append(int(u["prov"]))
                continue            # 这个师够不着边境线，留在原地如实报
            filled.add(g)
            assign.setdefault(g, []).append(u)
            used_uids.add(int(u["uid"]))
            plan.append({"prov": g, "units": 1, "hot": g in hot})
            free.remove(u)
            n_base += 1
        uncovered = sorted(gaps - filled)

        # ④ 富余师：就近加倍到热点位置（一省至多 +2），再富余原地留着
        extra_cnt: dict[int, int] = {}
        n_extra = 0
        for u in list(free):
            want = {p for p in hot if extra_cnt.get(p, 0) < 2}
            if not want:
                break
            g, _d = self._nearest_gap(int(u["prov"]), want,
                                      adj, ctrl, pass_cids)
            if g is None:
                missed.append(int(u["prov"]))
                continue
            extra_cnt[g] = extra_cnt.get(g, 0) + 1
            assign.setdefault(g, []).append(u)
            used_uids.add(int(u["uid"]))
            free.remove(u)
            n_extra += 1
        stayed = len(free)
        unreachable = sorted(set(missed))

        rows: list[dict] = []
        for dst, us in assign.items():
            rows.append({"dst": int(dst),
                         "addrs": [u["addr"] for u in us],
                         "origin": {int(u["addr"]): int(u["prov"]) for u in us}})
        n_sent = sum(len(r["addrs"]) for r in rows)
        out = {"active": True, "army": army, "target": tname,
               "positions": len(bset), "covered": len(covered),
               "garrison": len(garrison), "gaps": len(gaps),
               "uncovered": uncovered, "unreachable": unreachable,
               "sent_rows": plan, "units": n_sent,
               "base": n_base, "extra": n_extra, "stayed": stayed,
               "dry_run": bool(dry_run), "moved": 0}
        if not rows:
            out["note"] = ("边境位置一个个都有接管师站着，不需要再调——"
                           "或者手上根本没有能动的师。")
            return out
        if dry_run:
            out["note"] = (f"试运行：{len(bset)} 个边境位置，"
                           f"已驻 {len(covered)} 个，就近派 {n_sent} 个师"
                           f"（补缺 {n_base}、热点加倍 {n_extra}）"
                           + (f"，还缺 {len(uncovered)} 个位置没人"
                              if uncovered else "")
                           + (f"，{len(unreachable)} 个师够不着"
                              if unreachable else "") + "。")
            return out

        # ⑤ 下令 + 回读（与 attack_wide 同一套，别另立标准）
        r = self._apply(player_addr, rows, "包围",
                        deadline=time.time() + ATTACK_BUDGET)
        out["moved"] = r["done"]
        out["failed"] = r["failed"]
        out["note"] = r["note"]
        out["deferred"] = r.get("deferred", 0)
        out["dst_owner"] = r.get("dst_owner") or {}
        out["dst_ours"] = r.get("dst_ours") or {}
        if r.get("reasons"):
            out["reasons"] = r["reasons"]
        carrying = 0
        try:
            time.sleep(0.6)
            again = self._live.units_by_id(player_addr, sorted(used_uids))
            # **别用 target/path[-1]==dst 判定**（0.13.4 真机踩到）：引擎下单
            # 后把路径压成逐跳的，`target` 很快清零、`path` 只剩下一跳——
            # 多格移动永远凑不出"带着 dst"。正确的判据与 move_many 相同：
            # `order != 0 或 path 非空` = 这道令还挂在师身上。
            for u in again:
                if int(u.get("order") or 0) or (u.get("path") or []):
                    carrying += 1
        except Exception as exc:  # noqa: BLE001 验不了就如实说没验
            self._log(f"包围回读失败（{type(exc).__name__}: {exc}）")
            out["verified"] = False
        out["carrying"] = carrying
        out.setdefault("verified", True)
        return out

    @staticmethod
    def _nearest_gap(start: int, gaps: set[int], adj: dict,
                     ctrl: dict, pass_cids: set[int]) -> tuple[int | None, int]:
        """BFS 找最近的空缺口（省号, 距离），**只走我方/友邦控制的省**。

        为什么必须查可达：师走的是陆地邻接，中间隔着非我方地盘就过不去——
        0.13.3 真机「领了波兰省的令全体原地不动」就是没查这一步。起点本身
        是缺口时距离 0。找不到（隔着敌国/海）返回 (None, -1)，调用方让这个
        师原地待着并如实报，**绝不硬派**。
        """
        start = int(start)
        if start in gaps:
            return start, 0
        seen = {start}
        frontier = [start]
        dist = 1
        while frontier and dist <= 64:      # 64 步防御上限，正常用不到
            nxt: list[int] = []
            for p in frontier:
                for nb in adj.get(p) or ():
                    nb = int(nb)
                    if nb in seen:
                        continue
                    if ctrl.get(nb, -1) not in pass_cids:
                        continue            # 别国的地盘，师走不进去
                    if nb in gaps:
                        return nb, dist
                    seen.add(nb)
                    nxt.append(nb)
            frontier = nxt
            dist += 1
        return None, -1

    def advance(self, player_addr: int, target: int, max_units: int = 0,
                dry_run: bool = False, player_short: str = "",
                only_units: str = "") -> dict:
        """**推一格**：让与 target 相邻的我方部队进攻 target。

        为什么要有这个原语（0.9.23）：以前只有 `hold`（摆防线）和 `move`（调到某省），
        没有"进攻"这个动作。于是模型把进攻当成调兵使，四个毛病全从这一个缺口派生：

        - 只有"没在守线"的师才敢动（守线的师已经挂在线上，再 move 出去线就空了）；
        - 一进攻就把线抽空，因为它的动法就是 move；
        - 目标选得很远（省 362、省 3295），因为没有一个"旁边那一格"的概念；
        - 单个师被扔到纵深，后路没人接应。

        这里的语义就是人在地图上做的那一下：**从相邻的我方省，往那一格打**。

        `only_units` 给了就是**微操**：只有点名的那个师动，别人一个都不碰。
        「某个师朝哪一点进攻」是她手里的那只手，怎么用它（几个师、从哪绕、
        怎么围）是她自己的判断，代码不提供"包抄"这种成品动作。

        - 只动与 target 相邻、且站在那儿的我方师；别处的守线部队**一个都不动**；
        - 出发省各留 1 个守家（只有 1 个师时留不住，就全派出去）；
        - 目标必须与我方相邻（隔一格就打不了，得先推进）；
        - 报告里同时列出"相邻我方省里哪几个没人"——那是防线的空档，事实给她。
        """
        st = self._read_state()
        if not st:
            return {"active": False}
        ids = {int(i) for i in st.get("ids") or []}
        if not ids:
            raise CommandError("not_claimed", "现在没接管任何部队。")

        target = int(target)
        obs = self.observe(player_addr, player_short)
        pool, adj = obs["units"], obs["adj"]
        mine = [u for u in pool if int(u["uid"]) in ids]
        miss: list[str] = []
        picked_uid: list[int] = []
        if (only_units or "").strip():
            picked = self.pick_units(only_units, mine)
            if not picked["units"]:
                raise CommandError(
                    "no_such_unit",
                    f"你说的那几个师我一个都没认出来：「{only_units}」。"
                    f"可以写番号（第3山地师）、兵种（装甲/山地/SS），或者 uid。",
                    "报一下简报里那几个师的番号，或者直接说「装甲师」这种兵种。")
            mine = picked["units"]
            miss = picked["miss"]
            picked_uid = picked["uid"]

        neighbours = set(adj.get(target) or ())
        if not neighbours:
            raise CommandError("bad_input",
                               f"省 {target} 一个陆地邻省都没有，不是能打的地方。")

        # 出发省：既要是 target 的邻省，又得真有我们接管的师站在那儿。
        from_provs = sorted({int(u["prov"]) for u in mine
                             if int(u["prov"]) in neighbours})
        if not from_provs:
            where = sorted({int(u["prov"]) for u in mine})
            raise CommandError(
                "too_far",
                f"接管的师没有一个挨着省 {target}，这一格现在打不了"
                f"（我们的师在 {where[:12]}）。要打得先推进到它旁边。",
                "先把部队往前推一格到 target 的邻省，下一轮再打 target。")

        attackers = [u for u in mine if int(u["prov"]) in set(from_provs)]
        # **每个出发省留 1 个师守家**（0.9.23）：一开始这里是把该省的师全派走，
        # 于是 6590 那 12 个全扑上去、那一格空了——又变成"进攻把线抽空"。
        # 按引擎的守线规则（每省保底一个），出发省至少留 1。
        by_prov: dict[int, list] = {}
        for u in attackers:
            by_prov.setdefault(int(u["prov"]), []).append(u)
        keep: list[int] = []
        send: list = []
        for p, us in sorted(by_prov.items()):
            if len(us) <= 1:
                send.extend(us)          # 就一个师，没有可留的
                continue
            send.extend(us[:-1])         # 留最后一个在家
            keep.append(us[-1]["uid"])
        attackers = send
        # 相邻但我方没人驻守的省：防线空档，如实报给她
        idle_src = sorted(neighbours - set(from_provs))

        if max_units and len(attackers) > max_units:
            attackers = attackers[:max_units]

        rows = [{"dst": target,
                 "addrs": [u["addr"] for u in attackers]}]
        out = {"active": True, "army": st.get("army"), "target": target,
               "from_provs": from_provs, "attackers": len(attackers),
               "kept_home": keep, "idle_neighbours": idle_src,
               "picked": picked_uid, "miss": miss,
               "moved": 0, "dry_run": dry_run}
        if dry_run:
            out["note"] = (f"要从 {len(from_provs)} 个邻省出 {len(attackers)} 个师推省 "
                           f"{target}，出发省各留 {len(keep)} 个守家（试运行，没动手）")
            return out

        r = self._apply(player_addr, rows, f"推省 {target}")
        out["moved"] = r["done"]
        out["failed"] = r["failed"]
        out["note"] = r["note"]
        if r.get("reasons"):
            out["reasons"] = r["reasons"]

        nid = [p for p in idle_src]
        if nid:
            out["note"] += (f"；顺带说一句：挨着 {target} 的我方邻省里还有 "
                            f"{len(nid)} 个没有我们的师（{nid[:8]}），"
                            f"那些口子要不要补你自己定。")
        if miss:
            out["note"] += (f"；⚠ 这几个词我没认出对应的师："
                            f"{'、'.join(miss)}——它们一个都没动。")
        return out

    # ── 进攻线（仿游戏里那条）────────────────────

    def offensive(self, player_addr: int, target: int = 0, units: str = "",
                  player_short: str = "", stop: bool = False,
                  step: bool = True) -> dict:
        """**画一条进攻线**：她给目标 + 指定几个师，战线整体朝目标压过去。

        仿的是原游戏那个动作：在地图上拉一条线、指定几支部队，**整条线上的
        部队同时向前压**，战线一格一格整体前移，直到站到目标省上。

        0.10.2 那版是"算一条最短路、取路径上第一格"，被用户否掉：

        > 照你的写法，实现的效果是十几个师从一个宽度一省小缝隙里突入到敌军腹地。

        那版每次只认**一个**下一格，所以整个集团军永远从一个省宽的缺口往里钻。
        现在改成全线推进（`livegame.front_push`）：

        1. 有部队的**每一个**出发省，各找自己"当面之敌"（非我方邻省里离目标
           最近的那个，且不比自己更远——不许往回打）；
        2. 这些进攻**同一轮里一起下达**，推出去的是一整条带；
        3. 已经压过去、身后成了自己地盘的省，让部队**跟进**（`moves`），
           不然兵堆在后方、战线卡死。

        保证填线靠三层：

        1. 只派**本省**的兵去打本省的当面之敌，别处的线不动；
        2. 每个出发省各留 1 个守家（只剩 1 个的省不推，列进 `thin` 报给她）；
        3. **正在打的那些省不重复下令**——不会把同一批师反复往墙上撞。

        状态存在接管记录里（`plan.offensive`），插件重载后线还在。
        `stop=True` 撤线。
        """
        st = self._read_state()
        if not st:
            return {"active": False}
        plan = st.get("plan") or {}
        cur = dict(plan.get("offensive") or {})

        if stop:
            plan.pop("offensive", None)
            st["plan"] = plan
            self._write_state(st)
            return {"active": True, "stopped": True,
                    "note": ("进攻线撤了。已经下出去的令还在走，"
                             "要停就在地图上点掉，或者跟我说「停手」。")}

        # 设线 / 改线
        if target or (units or "").strip():
            obs = self.observe(player_addr, player_short)
            ids = {int(i) for i in st.get("ids") or []}
            pool = [u for u in obs["units"] if int(u["uid"]) in ids]
            spec = (units or "").strip()
            miss: list[str] = []
            if spec:
                picked = self.pick_units(spec, pool)
                if not picked["units"]:
                    raise CommandError(
                        "no_such_unit",
                        f"你说的那几个师我一个都没认出：「{spec}」。"
                        f"写番号（第3山地师）、兵种（装甲/山地/SS）或 uid 都行。",
                        "报一下简报里的番号，或者说「装甲师」这种兵种。")
                uids = picked["uid"]
                miss = picked["miss"]
            else:
                uids = sorted(ids)
            cur = {"target": int(target or cur.get("target") or 0),
                   "uids": uids, "pending": [], "step": 0, "log": []}
            if not cur["target"]:
                raise CommandError("bad_input",
                                   "进攻线要有个目标：说一个省号或者地名。")
            plan["offensive"] = cur
            st["plan"] = plan
            self._write_state(st)
            self._log(f"进攻线：目标 {cur['target']}，{len(uids)} 个师"
                      + (f"，没认出 {'、'.join(miss)}" if miss else ""))

        if not cur or not cur.get("target"):
            return {"active": True, "none": True,
                    "note": "现在没有进攻线。说「朝<某地>画一条进攻线」我就画。"}
        if not step:
            return {"active": True, "line": cur, "note": "进攻线在，这次没推。"}

        target_p = int(cur["target"])
        uids = {int(u) for u in cur.get("uids") or []}
        obs = self.observe(player_addr, player_short)
        ids = {int(i) for i in st.get("ids") or []}
        mine = [u for u in obs["units"]
                if int(u["uid"]) in ids and int(u["uid"]) in uids]
        if not mine:
            raise CommandError("no_such_unit",
                               "进攻线上指定的师一个都不在接管名单里了"
                               "（被打散、换防，或者交回指挥权了）。")

        holders: dict[int, list[int]] = {}
        for u in mine:
            holders.setdefault(int(u["prov"]), []).append(int(u["addr"]))

        ag = self._live.connect()
        try:
            fp = self._live.front_push(ag, player_addr, holders, target_p)
        finally:
            ag.close()

        if fp.get("why") == "map_cold":
            return {"active": True, "line": cur, "map_cold": True,
                    "note": ("进攻线（目标 %d）：版图这会儿是空的（后台正在重扫全服"
                             "控制图，一次十几秒）。等十几秒我再往下推，"
                             "不是你的线有问题。" % target_p)}

        pending = [int(p) for p in (cur.get("pending") or [])]
        if pending:
            got = set(self._live.controlled_provs(player_addr, pending))
            still = [p for p in pending if p not in got]
            new_done = [p for p in pending if p in got]
        else:
            still, new_done = [], []
        cur["log"] = (cur.get("log") or [])[-20:] + new_done
        cur["step"] = int(cur.get("step") or 0) + len(new_done)

        if fp.get("done"):
            cur["pending"] = []
            plan["offensive"] = cur
            st["plan"] = plan
            self._write_state(st)
            return {"active": True, "line": cur, "done": True,
                    "note": (f"进攻线（目标 {target_p}）：目标已经在我方手里了，"
                             f"这条线走完了。共推了 {cur.get('step', 0)} 格。")}

        # 组装这一轮要下的令：全线同时推 + 掉队的跟进
        rows: list[dict] = []
        pushed: list[int] = []
        moved: list[int] = []
        already = set(still)
        for f, n in fp.get("attacks") or []:
            if n in already:
                continue                      # 上一轮就在打，不重复下令
            us = holders.get(int(f)) or []
            send = us[:-1] if len(us) > 1 else []
            if not send:
                continue
            rows.append({"dst": int(n), "addrs": send})
            pushed.append(int(n))
            already.add(int(n))
        for f, m in fp.get("moves") or []:
            us = holders.get(int(f)) or []
            # 跟进的是**后方省**（已经不挨着敌人了），所以整个走光也不用留人。
            # 留 1 个的话每推一格就啃掉一个师，两格之后整条线就没兵了
            # （离线验证 _p185 实测到：第三轮起全线只剩 1 个师、推不动）。
            send = list(us)
            if not send:
                continue
            rows.append({"dst": int(m), "addrs": send})
            moved.append(int(m))

        thin = [int(p) for p in (fp.get("thin") or [])]
        if not rows:
            cur["pending"] = sorted(already)
            plan["offensive"] = cur
            st["plan"] = plan
            self._write_state(st)
            bits = [f"进攻线（目标 {target_p}）：这一轮没有能推的地方。"]
            if still:
                bits.append(f"还在打 {'、'.join(str(p) for p in still[:6])}。")
            if thin:
                bits.append(f"有 {len(thin)} 个出发省只剩 1 个师"
                            f"（{'、'.join(str(p) for p in thin[:6])}），"
                            f"抽不出人推——要推得往那儿添兵。")
            if fp.get("hold"):
                bits.append(f"{len(fp['hold'])} 个省既没有当面之敌也没法跟进。")
            # `waiting` 要如实回：工具那边拿它告诉调用方"在等，不是卡住了"。
            # 0.11.2 之前这里恒为 None，界面上看不出"是在打还是卡死"。
            return {"active": True, "line": cur, "stalled": True,
                    "waiting": (sorted(still) if still else None),
                    "thin": thin, "note": "".join(bits)}

        r = self._apply(player_addr, rows, f"进攻线（目标 {target_p}）")
        cur["pending"] = sorted(already)
        plan["offensive"] = cur
        st["plan"] = plan
        self._write_state(st)

        dist = None
        heads = "、".join(str(p) for p in pushed[:8]) or "（无）"
        note = (f"进攻线（目标 {target_p}）：**全线 {len(pushed)} 个省同时向前压**"
                f"（{heads}）")
        if moved:
            note += f"，另有 {len(moved)} 个省让部队跟进到新战线"
        note += f"。{r.get('note') or ''}"
        if still:
            note += f" 上一轮还在打的：{'、'.join(str(p) for p in still[:5])}。"
        if thin:
            note += (f" ⚠ 有 {len(thin)} 个出发省只剩 1 个师"
                     f"（{'、'.join(str(p) for p in thin[:5])}），"
                     f"为了不留空档没让它们推——想推得往那儿添兵。")
        return {"active": True, "line": cur, "pushed": pushed, "moved": moved,
                "thin": thin, "still": still, "moved_units": r.get("moved", 0),
                "note": note}

    def _apply(self, player_addr: int, rows: list[dict],
               what: str, deadline: float = 0.0) -> dict:
        """真正下命令。逐省一组，记录下达目标用于下一轮冲突检测。

        `deadline` 是**绝对时间**（time.time()）。一格里几百个师、十几个目标省
        的时候，逐省各算一遍路线能磨掉半分钟，把宿主的看门狗撞穿——超时就
        收手，剩下的下一句令再推，别让一句"进攻"变成一次超时。
        """
        done, failed = 0, 0
        issued = []
        reasons: list[str] = []
        unchecked = 0
        deferred = 0
        dst_owner: dict[int, str] = {}
        dst_ours: dict[int, bool] = {}
        for i, row in enumerate(rows):
            if deadline and time.time() > deadline:
                deferred = len(rows) - i
                break
            dst = int(row["dst"])
            addrs = [int(a) for a in row["addrs"]]
            if not addrs:
                continue
            try:
                res = self._live.move_many(player_addr, addrs, dst, replace=True)
                part = res.get("results") or []
                ok = sum(1 for r in part if r.get("ok"))
                done += ok
                failed += len(addrs) - ok
                if any(r.get("checked") is False for r in part):
                    unchecked += 1
                # 「这一格现在归谁」是判断"打进敌国"和"在自己家挪"的唯一依据。
                # 以前这个信息在 move_many 里算完就丢了，工具只能说"已下令"，
                # 用户看到部队不动也不知道是没宣战。
                if res.get("dst_ours") is not None:
                    dst_ours[dst] = bool(res.get("dst_ours"))
                if res.get("dst_owner"):
                    dst_owner[dst] = str(res["dst_owner"])
                for r in part:
                    if not r.get("ok") and r.get("error"):
                        msg = str(r["error"])
                        if msg not in reasons:
                            reasons.append(msg)
                if ok:
                    # at 是复盘用的：下一份简报要能说"上次你让 3 个师去 1889，
                    # 那是 10:12 的事"。没有时间戳就分不清"刚到"和"几天前下的令"。
                    # origin 记"下这道令的时候它在哪个省"——引擎不接这条令时
                    # （典型：没宣战，敌国那一格进不去），师会原地不动，
                    # 没有 origin 就只能报成"被调去别处"，那是错话。
                    issued.append({"dst": dst, "addrs": addrs, "at": time.time(),
                                   "origin": dict(row.get("origin") or {})})
            except Exception as exc:  # noqa: BLE001 一单失败不能拖垮整轮
                failed += len(addrs)
                self._log(f"{what}：调到 {dst} 失败 {type(exc).__name__}: {exc}")
                reasons.append(f"调到 {dst} 出错：{type(exc).__name__}: {exc}")
        st = self._read_state()
        plan = st.get("plan") or {}
        # 0.9.17：issued 要累积——守线和进攻可能在同一轮各下一单，
        # 后一单不能把前一单的记录冲掉（冲掉就等于那批师没人核对）。
        prev = list(plan.get("issued") or [])
        plan["issued"] = (prev + issued)[-80:]
        plan["at"] = time.time()
        st["plan"] = plan
        self._write_state(st)

        note = f"{what}：下达 {done} 个师，失败 {failed} 个"
        if deferred:
            note += f"；还有 {deferred} 个省这一轮没轮到（时间不够，下一句接着推）"
        if reasons:
            # 0.9.22：失败原因要浮上来。只报"失败 N 个"等于把
            # "要穿过波兰但你还没宣战"这种可操作的信息吞掉了。
            note += "。原因：" + "；".join(reasons[:3])
        if unchecked:
            note += (f"（另有 {unchecked} 处没读到国家归属，路线没做通行权检查——"
                     f"走没走到以游戏里为准）")
        return {"ok": True, "dry_run": False, "done": done, "failed": failed,
                "reasons": reasons, "rows": issued, "note": note,
                "deferred": deferred,
                "dst_owner": dst_owner, "dst_ours": dst_ours}

    # ── 摊兵：照引擎的摆法 ────────────────────

    @staticmethod
    def _quotas(n_units: int, front: list[int], adj: dict,
                dist: dict, mine: set) -> dict[int, int]:
        """每省该放几个师 —— **照引擎的行为规则，不是拟合某个快照**。

        0.9.17 真机采样得到两条硬事实：
          ① 第12集团军 10 省 10 师，**每省正好 1 个**——不管该省本省敌师是
             1 个还是 7 个。"每省保底 1 个、不许空防"是引擎的底线。
          ② 第5集团军 22 师，12809 一省堆了 17 个（本省敌 20，与 5075 并列
             最高）——富余兵力往**最激烈的战线**堆，不是平均摊。
        但实际分布还掺了战斗宽度排队、补给、玩家手动这些历史因素（第9集团军
        1986 只留 2 个、7982 堆 15 个，无法用任何一次性公式反推），所以这里
        实现的是**可解释的反应式规则**，而不是去拟合快照：
          1) 每个接敌省保底 1 个（师不够时按"本省敌师多"的省优先）；
          2) 富余的师优先补"打这一省还差几个"（本省敌师数 +1 = 够打的量）；
          3) 都打够了还有富余 → 全堆给本省敌师最多的省（最激烈战线）；
          4) 绝不从已经满足配额的省抽人（避免来回搬兵）。
        """
        if not front or n_units <= 0:
            return {}
        enemy_of: dict[int, int] = {}
        for p in front:
            own = 0
            for a, c in (dist.get(p) or {}).items():
                if int(a) not in mine:
                    own += c
            enemy_of[p] = own
        order = sorted(front, key=lambda p: (-enemy_of[p], p))

        q = {p: 0 for p in front}
        left = n_units
        # 1) 保底：每省 1 个，本省敌师多的省先拿
        for p in order:
            if left <= 0:
                break
            q[p] = 1
            left -= 1
        # 2) 富余：补"够打"的缺口，其次堆给最激烈战线
        while left > 0:
            best_p = None
            best_demand = 0
            for p in front:
                demand = max(0, enemy_of[p] + 1 - q[p])
                if demand > best_demand:
                    best_demand = demand
                    best_p = p
            if best_p is None:      # 每省都够打了，剩下全给最激烈的那条线
                best_p = max(front, key=lambda x: (enemy_of[x], -x))
            q[best_p] += 1
            left -= 1
        return q

    def _fill(self, player_addr: int, player_short: str = "",
              front_provs: list[int] | None = None,
              max_units: int = 3, dry_run: bool = False,
              what: str = "守线", only_units: str = "") -> dict:
        """把兵补到这条线上 —— **只执行，不做决策**（M4'）。

        `front_provs` 是谁给的，决定这是谁的决定：
        - 给了 → **YUI/玩家点名要守的那几个省**，原样用，代码不判断该不该守；
        - 没给 → 兜底的"所有接敌省"（只有内部 dispatch 会这么调）。
        摆法（每省几个师、从哪抽人）按引擎实测规则（`_quotas`），这是执行细节。

        `only_units` 是她点名要动的那几个师（写法人话/番号/兵种皆可）。给了就
        只在这几个师里摆，别处一个都不碰——"点谁守哪里"靠它。
        """
        st = self._read_state()
        if not st:
            return {"active": False}
        obs = self.observe(player_addr, player_short)
        units, dist, adj = obs["units"], obs["dist"], obs["adj"]
        addr_short = obs["addr_short"]
        ids = {int(i) for i in st.get("ids") or []}
        mine = set(ids)

        picked: dict = {"units": units, "uid": [], "miss": []}
        if (only_units or "").strip():
            picked = self.pick_units(only_units, units)
            if not picked["units"]:
                raise CommandError(
                    "no_such_unit",
                    f"你说的那几个师我一个都没认出来：「{only_units}」。"
                    f"可以写番号（第3山地师）、兵种（装甲/山地/SS），或者 uid。",
                    "报一下简报里那几个师的番号，或者直接说「装甲师」这种兵种。")
            keep = {int(u["uid"]) for u in picked["units"]}
            units = picked["units"]
            ids &= keep
            mine &= keep

        # 冲突检测：师的行军目标被我改过 → 玩家动过 → 让出
        issued = {int(a): int(r["dst"])
                  for r in (st.get("plan") or {}).get("issued") or []
                  for a in r["addrs"]}
        released = []
        for u in units:
            want = issued.get(int(u["addr"]))
            if want is not None and int(u["target"] or 0) not in (0, want):
                released.append(u["uid"])
                ids.discard(int(u["uid"]))
                mine.discard(int(u["uid"]))
        if released:
            st["ids"] = sorted(ids)
            self._write_state(st)

        units = [u for u in units if int(u["uid"]) in ids]
        # 我方控制/驻扎的省
        my_provs = {int(u["prov"]) for u in units}
        # 0.9.18 修：判断敌我要按**国籍**（接管名单只有这一支部队的师，
        # 本国别处的师不能被当成敌军——真机出现过"德国 42"的乌龙）。
        #
        # 0.9.22 修：**player_addr 必须无条件算自己人**。以前只认 addr_short
        # 里名字等于 player_short 的地址，而 addr_short 来自 900 秒 TTL 的
        # 缓存——缓存一冷它就是空的，于是"不是我的全算敌人"，每个有部队的省
        # 都被判成交火中，`free` 恒为空，**任何守线命令都下不出去**（真机表现：
        # 「手上的师都在路上或正在打，先不动」）。player_addr 是调用方直接给的，
        # 不依赖任何缓存，拿它兜底就不会再有这个死锁。
        mine_all = {int(player_addr)}
        mine_all |= {int(a) for a, s in addr_short.items()
                     if player_short and s == player_short}
        # 「在打」要按**已知敌国**判，不是"不是我就算敌人"：
        # 盟友/仆从同驻一个省是常态（1939 德国+斯洛伐克），那不算交火。
        # 敌国名单来自这局战争的参战范围；读不到就当没有敌人——
        # 引擎本来就不会把交火中的师调走，放宽只会更安全。
        enemy_names = self._live.enemy_names()
        if front_provs:
            # 她点名的线：合法就照用，不合法就**如实说**哪几个到不了。
            #
            # 「够得着」的基准是 **我方控制的全部省**，不是已接管部队脚下那几块：
            # 部队走的是本国领土。0.9.22 之前只认「已接管部队的邻省」，
            # 1939 德国铺波兰前线时，正面 34 个省里 27 个是德国自己的，
            # 但接管的第 4 集团军在南边斯洛伐克，于是 25 个省被判"够不着"，
            # 整条线一个兵都不摆——她看到的就是"连部队驻扎的省也不认"。
            my_reach = set(my_provs)
            # 工具路径下全服控制图会被"让位"机制放弃（避免 SCANALL 饿死工具
            # 查询），所以这儿再按需直读她点名的这几个省的控制者：
            # 几十次 RD，毫秒级，跟任何缓存无关。0.9.22 真机就是栽在这——
            # 探针里够得着，一进插件控制图为空，25 个省又全"够不着"。
            # **含友邦**：军事通行权下盟友/仆从的省也走得进去。
            # 友邦名单在 controlled_provs 内部解析（也走只吃缓存的路径）。
            try:
                here = self._live.controlled_provs(
                    player_addr, list(front_provs))
                if here:
                    my_reach |= here
            except Exception as exc:  # noqa: BLE001 读不到就退回缓存判定
                self._log(f"按需读省控制者失败（{type(exc).__name__}: {exc}）")
            # 够得着 = 自己控制/驻军，或者和我方控制的省相邻（往前推一格）
            touch: set[int] = set()
            for q in my_reach:
                touch.update(adj.get(q) or ())
            ok_set = my_reach | touch

            front = []
            bad = []
            for p in front_provs:
                p = int(p)
                (front if p in ok_set else bad).append(p)
            front = sorted(set(front))
            if bad and not front:
                # 一个都够不着才真的没法动，这时候照实说
                return {"active": True, "army": st.get("army"),
                        "units": len(units), "front": [], "bad": bad,
                        "moved": 0, "released": released,
                        "note": f"这 {len(bad)} 个省我一个都够不着"
                                f"（不和我方领土相邻），没法守：{bad}。"}
        else:
            front = []
            for p in my_provs:
                for nb in adj.get(p) or ():
                    slot = dist.get(int(nb)) or {}
                    if any(enemy_names and addr_short.get(int(a)) in enemy_names
                           for a in slot):
                        front.append(p)
                        break
            front.sort()
        q = self._quotas(len(units), front, adj, dist, mine_all)

        cur: dict[int, int] = {}
        inbound: dict[int, int] = {}
        # 正在打的省：本省就有**敌国**的兵。这些师抽不得（引擎也不会把
        # 交火中的师调走），否则等于临阵脱逃。
        # 判据必须是"已知敌国"，不能是"不是我就算敌人"——后者在
        # addr_short 缓存冷掉时会把每个省都判成交火，`free` 恒为空，
        # 于是**任何守线命令都下不出去**（0.9.22 真机死锁）。
        fighting = {p for p in my_provs
                    if any(enemy_names and addr_short.get(int(a)) in enemy_names
                           for a in (dist.get(p) or {}))}
        free = []
        # 她**点名**了要动哪几个师时，不走"只挑空闲的"过滤：那是她一一看过
        # 才点的，正在行军/正在打也是她的选择。以前一律过滤，真机上就出现
        # 「点了第3山地师，回一句『手上的师都在路上或正在打，先不动』」——
        # 用户报的「只会调动空闲部队进攻」正是这个。
        explicit = bool((only_units or "").strip())
        for u in units:
            p = int(u["prov"])
            # 「在不在行军」要看 **path**，不是 target。
            # 0.9.22 真机实测：下了移动令之后 order 从 1 变 2、path 是一整条
            # 路线（终点就是目标省），但 +0x378 的 target 和 +0x610 的 remain
            # 都是 0——只看 target 会把正在行军的师当成空闲，重复下令来回折腾。
            route = list(u.get("path") or [])
            t = int(u["target"] or 0) or (int(route[-1]) if route else 0)
            if t:
                inbound[t] = inbound.get(t, 0) + 1
            if explicit and p not in fighting:
                free.append(u)
            elif not t and p not in fighting:
                free.append(u)
            cur[p] = cur.get(p, 0) + 1

        need = {p: q[p] - cur.get(p, 0) - inbound.get(p, 0) for p in q}
        out = {"active": True, "army": st.get("army"), "units": len(units),
               "front": front, "quotas": q, "need": need,
               "released": released, "moved": 0, "dry_run": dry_run}
        if front_provs and bad:
            # 够得着的照守，够不着的如实列出来——以前是"有一个够不着就整条
            # 线不动"，那等于她点了 34 个省、结果一个兵都不摆。
            out["bad"] = bad
            out["note"] = (f"够得着的 {len(front)} 个省我摆上了；"
                           f"另有 {len(bad)} 个够不着（不和我方领土相邻），"
                           f"这几个没摆：{bad}。")
        elif front_provs:
            out["note"] = f"这条线 {len(front)} 个省都够得着。"
        if released:
            out["note"] = (f"这 {len(released)} 个师你手动动过，我交回指挥权。"
                           + (out.get("note") or ""))
        if not front:
            out["note"] = (out.get("note") or "") + "没有要守的省。"
            return out
        if not free:
            out["note"] = (out.get("note") or "") + "手上的师都在路上或正在打，先不动。"
            return out

        rows = []
        used = 0
        for p in sorted(need, key=lambda x: -need[x]):
            k = min(need[p], len(free), max_units - used)
            if k <= 0 or need[p] <= 0:
                continue
            # 就近：已在邻省的师优先，其余随便（引擎也是就近抽）
            near = [u for u in free if int(u["prov"]) in (adj.get(p) or ())]
            got = (near + [u for u in free if u not in near])[:k]
            rows.append({"dst": p, "addrs": [u["addr"] for u in got]})
            free = [u for u in free if u not in got]
            used += len(got)
            if used >= max_units:
                break
        if not rows:
            out["note"] = out.get("note") or "线上不缺人。"
            return out
        if dry_run:
            out["rows"] = rows
            out["note"] = (f"要补 {len(rows)} 处，共 {used} 个师"
                           f"（试运行，没动手）")
            return out
        r = self._apply(player_addr, rows, what)
        out["moved"] = r["done"]
        out["rows"] = r["rows"]
        out["note"] = r["note"]
        return out

    def dispatch(self, player_addr: int, player_short: str = "",
                 enemies: set[str] | None = None,
                 allies: set[str] | None = None,
                 max_units: int = 3, dry_run: bool = False) -> dict:
        """（内部兜底）算"所有接敌省"当线，再交给 `_fill`。

        M4' 之后循环里**不再自动调它**——守哪些省由 YUI 说，走 `hold()`。
        """
        return self._fill(player_addr, player_short, None, max_units, dry_run, "守线")

    def tick(self, player_addr: int, player_short: str = "",
             auto_attack: bool = False, enemies: set[str] | None = None,
             max_units: int = 3, allies: set[str] | None = None) -> dict:
        """**只观察，不再自己派兵**（0.9.18 / M4'）。

        0.9.16 之前这里会自动找最弱的省冲、0.9.17 改成自动守线——都是代码
        在替她做战术判断。用户要的是让她自己学，所以这个入口现在只剩观察：
        读一遍状态、返回师数和位置，一个字都不下。

        决策走这两条路：
        - 她说"守这几个省" → `hold()`（守哪些省她定，怎么摆按引擎规则）；
        - 她说"派 N 个师去 X" → 工具层的 move。
        """
        st = self._read_state()
        if not st:
            return {"active": False}
        # 0.9.18（M4'）：tick **不再自己派兵**。决策权已经交给 YUI——守哪
        # 条线、往哪推由她说，代码只在她明确下令时（hold/move）动手。
        # 这里保留只为兼容旧调用点，它现在是一个纯观察函数，永远 moved=0。
        obs = self.observe(player_addr)
        return {"active": True, "army": st.get("army"),
                "units": len(obs["units"]), "released": [], "moved": 0,
                "note": "（只观察，不动兵）"}
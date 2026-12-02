"""资料库面板后端：给引导界面提供数据，负责重建 / 切换世界。

前端在 `static/` 下（纯 HTML+JS），通过 `plugin_entry` 调这里的函数：

    world_snapshot   面板当前状态（游戏、mod、已有世界、进度）
    world_scan       重新找游戏、列启用中的 mod
    world_preview    数一下各个候选世界的规模（省/州/国名，秒出）
    world_build      开始生成资料库（后台线程，不阻塞宿主）
    world_progress   查生成进度
    world_switch     切换当前使用的世界
    world_delete     删掉一个世界

**为什么不在这里做重活**：生成一个世界要扫 34 MB 的 provinces.bmp，20~40 秒。
宿主对单次工具调用有看门狗，所以「生成」只负责起线程，「查进度」负责轮询。
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

from . import atlas, config, save_meta

__all__ = [
    "current_world_id",
    "delete_world",
    "detect_game",
    "load_current",
    "preview_worlds",
    "progress",
    "set_current",
    "snapshot",
    "start_build",
    "startup_progress",
    "startup_ready",
    "startup_reset",
    "startup_run",
    "startup_saves",
    "startup_status",
    "switch_world",
    "world_mod_state",
    "world_root",
]

# 后台生成任务的状态（模块级单例：同一时刻只允许一个生成任务）
_BUILD: dict = {
    "running": False,
    "percent": 0.0,
    "phase": "",
    "error": "",
    "world_id": "",
    "started": 0.0,
    "finished": 0.0,
    "ok": False,
    "warnings": [],
    "result": {},
}
_LOCK = threading.Lock()


def world_root() -> Path:
    """资料库根目录：data/atlas/。"""
    return Path(config.data_dir()) / "atlas"


def _current_file() -> Path:
    return world_root() / "current.json"


def current_world_id() -> str:
    p = _current_file()
    if not p.is_file():
        return ""
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(raw.get("id") or "") if isinstance(raw, dict) else ""


def set_current(world_id: str) -> None:
    """把某个世界设为当前。世界不存在就不写——免得 current.json 指向空气。"""
    if world_id and not (world_root() / world_id / "meta.json").is_file():
        return
    root = world_root()
    root.mkdir(parents=True, exist_ok=True)
    _current_file().write_text(
        json.dumps({"id": world_id, "at": time.time()}, ensure_ascii=False),
        encoding="utf-8")


def current_adjacency() -> dict[int, list[int]] | None:
    """当前世界的邻接表（键已转成 int）。没建过资料库就返回 None。

    只读 adjacency.json 一个文件——别为了邻接把整个世界（几 MB）都读进来。
    """
    wid = current_world_id()
    if not wid:
        return None
    p = world_root() / wid / "adjacency.json"
    if not p.is_file():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not raw:
        return None
    try:
        return {int(k): list(v) for k, v in raw.items()}
    except (TypeError, ValueError):
        return None


_NAMES_CACHE: dict = {"wid": None, "data": None}


def current_names() -> dict | None:
    """当前世界的地名表（州名 / 国名 / 城市名 / 省→州）。没有资料库返回 None。

    一次读三个小文件，比让调用方各读各的省事，也保证它们来自同一个世界。
    按世界 id 缓存——_places() 每次调用都会进来，不缓存的话每次都读几百 KB。
    """
    wid = current_world_id()
    if not wid:
        return None
    if _NAMES_CACHE["wid"] == wid and _NAMES_CACHE["data"]:
        return _NAMES_CACHE["data"]
    d = world_root() / wid
    if not (d / "meta.json").is_file():
        return None
    states: dict[int, str] = {}
    prov_to_state: dict[int, int] = {}
    try:
        raw = json.loads((d / "states.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    for sid, st in (raw or {}).items():
        try:
            states[int(sid)] = str((st or {}).get("name") or "")
            for pid in (st or {}).get("provs") or []:
                prov_to_state.setdefault(int(pid), int(sid))
        except (TypeError, ValueError, AttributeError):
            continue
    countries: dict[str, str] = {}
    try:
        countries = {str(k): str(v) for k, v in json.loads(
            (d / "countries.json").read_text(encoding="utf-8")).items()}
    except (OSError, ValueError, AttributeError):
        pass
    cities: dict[str, str] = {}
    try:
        cities = {str(k): str(v) for k, v in json.loads(
            (d / "cities.json").read_text(encoding="utf-8")).items()}
    except (OSError, ValueError, AttributeError):
        pass
    if not states and not countries:
        return None
    out = {"states": states, "countries": countries, "cities": cities,
           "prov_to_state": prov_to_state, "world": wid}
    _NAMES_CACHE["wid"] = wid
    _NAMES_CACHE["data"] = out
    return out


def load_current() -> dict | None:
    """读当前生效的那个世界的完整数据。没有就返回 None。"""
    wid = current_world_id()
    if not wid:
        return None
    return atlas.load_world(world_root(), wid)


# ──────────────────────────── 发现游戏 / mod ────────────────────────────


def detect_game(game_dir_override: str = "") -> dict:
    """找游戏安装目录，并列出每个目录下启用的 mod。"""
    dirs: list[Path] = []
    override = (game_dir_override or "").strip()
    if override:
        p = Path(override)
        if p.is_dir():
            dirs = [p]
    if not dirs:
        try:
            dirs = list(config.detect_game_dirs())
        except Exception:  # noqa: BLE001 探测失败不该把面板打挂
            dirs = []

    out = []
    for d in dirs:
        try:
            version = config.game_dir_version(d)
        except Exception:  # noqa: BLE001
            version = ""
        try:
            mods = atlas.discover_mods(d)
        except Exception:  # noqa: BLE001
            mods = []
        out.append({
            "dir": str(d),
            "version": version,
            "mods": [m.as_dict() for m in mods],
            "mod_names": [m.name for m in mods],
        })
    return {"ok": bool(out), "game_dirs": out}


# ────────────────────────── mod 对得上对不上 ──────────────────────────
#
# 0.12.7 之前这里是这么写的：
#
#     want_mods = {m.name for m in atlas.discover_mods(game)}
#     have_mods = {m["name"] for m in meta["mods"]}
#     if want_mods - have_mods: 报"缺 mod"
#
# 按字符串严格比，只要同一个 mod 在两边的**叫法**不一样，就会平白无故
# 报"缺 mod"。用户改都没改就看见红字（原话：「莫名其妙显示缺 mod」）。
# 实际会撞上的几种叫法差异：
#
#   - 描述文件里是 "The Fire Rises 1.0.6a"，文件夹叫 "The Fire Rises"
#   - 创意工坊订阅的目录名是一串数字，描述文件里才是中文名
#   - 有的 mod 名字带全角括号 / 结尾序号（"汉化(简中)" vs "汉化"）
#   - 世界是更早版本建的，那时 mod 还没改名
#
# 所以比较改成**归一化 key 取交集**：空格、标点、版本号、大小写全部忽略，
# 名字或路径目录名任一能对上就算同一个 mod。
_MOD_PUNCT = re.compile(r"[\s\-_·.,，。()（）\[\]【】]+")
_MOD_VER = re.compile(r"v?\d+(?:[._]\d+)*[a-z]?", re.I)


def _mod_key(name: str = "", path: str = "") -> str:
    """把一个 mod 的某种"叫法"归一化成可比字符串。空串表示这个叫法没用。"""
    out = []
    for raw in (name, Path(path).name if path else ""):
        s = str(raw or "").strip().lower()
        if not s:
            continue
        s = _MOD_PUNCT.sub("", s)
        s = _MOD_VER.sub("", s)          # 去掉 1.0.6a / v2 / 31 这类版本与序号
        s = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", s)
        if s:
            out.append(s)
    # 名字和目录名归一化后可能撞成同一个，用最长的那个当 key 更稳
    return max(out, key=len) if out else ""


def _mod_keys(m: dict) -> set:
    keys = {_mod_key(str(m.get("name") or ""), str(m.get("path") or ""))}
    keys.discard("")
    return keys


def _mod_list(raw) -> list[dict]:
    """把 meta 里的 mods 统一成 [{name, path}]。

    兼容两种历史格式：`[{name, version, path}]`（现行）和 `["名字"]`（老格式）。
    """
    out: list[dict] = []
    for m in raw or []:
        if isinstance(m, dict):
            out.append({"name": str(m.get("name") or ""),
                        "path": str(m.get("path") or "")})
        elif isinstance(m, str) and m.strip():
            out.append({"name": m, "path": ""})
    return out


def world_mod_state(meta: dict, game: dict | None) -> dict:
    """当前启用的 mod 和这个世界是按哪组 mod 建的，差在哪。

    返回 {same, missing, extra, enabled, world}：
      missing = 启用了、但这个世界没读进去的（世界的名字会对不上）
      extra   = 世界里有、现在没启用的（世界可能是按旧组合建的）
    """
    have = _mod_list((meta or {}).get("mods"))
    if not have:
        # 老格式的 meta 只有 mod_names
        have = _mod_list((meta or {}).get("mod_names"))
    want = _mod_list((game or {}).get("mods"))

    have_keys = [_mod_keys(m) for m in have]
    want_keys = [_mod_keys(m) for m in want]

    def _hit(keys: set, pool: list) -> bool:
        # 归一化后是空串的（名字全是数字/符号）没法比，退回原字符串比
        if keys:
            return any(keys & p for p in pool if p)
        return False

    missing = [m["name"] for m in want if not _hit(_mod_keys(m), have_keys)]
    extra = [m["name"] for m in have if not _hit(_mod_keys(m), want_keys)]
    return {
        "same": not missing and not extra,
        "missing": missing,
        "extra": extra,
        "enabled": [m["name"] for m in want],
        "world": [m["name"] for m in have],
    }


def _count_side(files: atlas.WorldFiles) -> dict:
    """快速估一个世界的规模：数 definition.csv 行 + history/states 的州。"""
    csv_path = files.find("map/definition.csv")
    provinces = 0
    if csv_path is not None:
        try:
            text = csv_path.read_text(encoding="utf-8", errors="replace")
            provinces = sum(1 for ln in text.splitlines() if ln.count(";") >= 4)
        except OSError:
            provinces = 0
    states = 0
    for f in files.glob("history/states", "*.txt"):
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        states += atlas.count_states_in(text)
    return {"provinces": provinces, "states": states}


def preview_worlds(game_dir: str, mod_indexes: list[int] | None = None) -> dict:
    """列出这个游戏目录能生成哪些世界。

    `mod_indexes` 指「用前 N 个启用的 mod」——None 表示全用。
    第一项永远是原版（不带 mod），方便对比。
    """
    game = Path(game_dir) if game_dir else None
    if game is None or not game.is_dir():
        return {"ok": False, "error": "游戏目录不对", "options": []}
    try:
        version = config.game_dir_version(game)
    except Exception:  # noqa: BLE001
        version = ""
    try:
        rep = atlas.discover_mods_report(game)
        mods = list(rep["mods"])
        skipped = list(rep["skipped"])
    except Exception:  # noqa: BLE001
        rep, mods, skipped = {}, [], []
    try:
        pool = atlas.all_mods(game)
    except Exception:  # noqa: BLE001
        pool = []

    options: list[dict] = []

    def _add(label: str, subset: list[atlas.ModInfo]) -> None:
        try:
            files = atlas.WorldFiles(game, subset)
            size = _count_side(files)
        except Exception as exc:  # noqa: BLE001
            options.append({"label": label, "error": f"{type(exc).__name__}: {exc}",
                            "mods": [m.name for m in subset]})
            return
        options.append({
            "label": label,
            "version": version,
            "mods": [m.as_dict() for m in subset],
            "mod_names": [m.name for m in subset],
            "provinces": size["provinces"],
            "states": size["states"],
            "files": files.describe(),
        })

    _add("原版", [])
    if mods:
        if mod_indexes is None:
            _add("原版 + " + " + ".join(m.name for m in mods), list(mods))
        else:
            for n in mod_indexes:
                n = int(n)
                if 1 <= n <= len(mods):
                    _add("前 %d 个 mod" % n, mods[:n])
    # 0.11.1：把**全量清单**也交出去，让用户能勾"我要读哪几个"，
    # 不必先在启动器里打开某个 mod 才能建它的数据。
    return {"ok": True, "game_dir": str(game), "version": version,
            "options": options,
            "user_dir": rep.get("user_dir") or "",
            "enabled_mods": [m.as_dict() for m in mods],
            "all_mods": [m.as_dict() for m in pool],
            "skipped": skipped}


# ──────────────────────────── 生成（后台） ────────────────────────────


def progress() -> dict:
    with _LOCK:
        return dict(_BUILD)


def _runner(game_dir: Path, mods: list[atlas.ModInfo], version: str) -> None:
    def _p(pct: float, phase: str) -> None:
        with _LOCK:
            _BUILD["percent"] = round(float(pct) * 100.0, 1)
            _BUILD["phase"] = str(phase or "")

    try:
        data = atlas.build_world(game_dir, mods, version, progress=_p)
        _p(0.98, "落盘")
        out = atlas.write_world(world_root(), data)
        meta = data["meta"]
        meta["id"] = out.name
        world_id = out.name
        with _LOCK:
            _BUILD.update({
                "running": False, "ok": True, "percent": 100.0, "phase": "完成",
                "world_id": world_id, "finished": time.time(),
                "warnings": list(meta.get("warnings") or [])
                            + [f"没读进来的 mod：{s.get('name')}——{s.get('reason')}"
                               for s in (_BUILD.get("skipped") or [])],
                "result": {"id": world_id, "provinces": meta.get("provinces"),
                           "states": meta.get("states"),
                           "countries": meta.get("countries"),
                           "build_seconds": meta.get("build_seconds")},
            })
        # 第一次生成成功就自动设为当前世界——用户点完引导就能直接用
        if not current_world_id():
            set_current(world_id)
    except Exception as exc:  # noqa: BLE001 后台任务要把错误带回面板
        with _LOCK:
            _BUILD.update({
                "running": False, "ok": False, "percent": 0.0,
                "phase": "失败", "finished": time.time(),
                "error": f"{type(exc).__name__}: {exc}",
            })


def start_build(game_dir: str, mod_indexes: list[int] | None = None,
                mod_names: list[str] | None = None) -> dict:
    """开始生成。已经在跑就拒绝，避免两个线程同时抢写。

    `mod_names` 是 0.11.1 加的：**按名字从全量清单里挑**，不必先在启动器里
    把 mod 打开。想给 TFR 单独建一份数据，直接在插件里点它就行。
    没给 `mod_names` / `mod_indexes` 就按启动器当前启用的那套（旧行为）。
    """
    with _LOCK:
        if _BUILD.get("running"):
            return {"ok": False, "error": "上一次生成还没结束，等它跑完"}
        _BUILD.update({
            "running": True, "ok": False, "percent": 0.0, "phase": "准备",
            "error": "", "world_id": "", "started": time.time(),
            "finished": 0.0, "warnings": [], "result": {},
        })

    game = Path(game_dir) if game_dir else None
    if game is None or not game.is_dir():
        with _LOCK:
            _BUILD.update({"running": False, "ok": False, "phase": "失败",
                           "error": "游戏目录不对"})
        return {"ok": False, "error": "游戏目录不对"}

    try:
        version = config.game_dir_version(game)
    except Exception as exc:  # noqa: BLE001
        with _LOCK:
            _BUILD.update({"running": False, "ok": False, "phase": "失败",
                           "error": f"{type(exc).__name__}: {exc}"})
        return {"ok": False, "error": str(exc)}

    skipped: list[dict] = []
    try:
        if mod_names:
            mods, miss = atlas.mods_by_names(game, list(mod_names))
            skipped = [{"name": n, "reason": "这个 mod 没找到（名字对不上）"}
                       for n in miss]
        else:
            rep = atlas.discover_mods_report(game)
            mods = list(rep["mods"])
            skipped = list(rep["skipped"])
    except Exception as exc:  # noqa: BLE001
        with _LOCK:
            _BUILD.update({"running": False, "ok": False, "phase": "失败",
                           "error": f"{type(exc).__name__}: {exc}"})
        return {"ok": False, "error": str(exc)}

    if mod_indexes is not None:
        picked2: list[atlas.ModInfo] = []
        for n in mod_indexes:
            n = int(n)
            if 1 <= n <= len(mods):
                picked2.append(mods[n - 1])
        mods = picked2

    # 读不进来的 mod 一定要说出来：世界 id 是按 mod 集合算的，
    # 少一个就是另一个世界，界面上一个字不说等于骗人。
    if skipped:
        with _LOCK:
            _BUILD["skipped"] = skipped

    threading.Thread(target=_runner, args=(game, mods, version),
                     name="hoi4-atlas-build", daemon=True).start()
    return {"ok": True, "started": True, "mods": [m.name for m in mods],
            "skipped": skipped}


# ──────────────────────────── 切换 / 删除 ────────────────────────────


def _safe_id(world_id: str) -> str:
    wid = str(world_id or "").strip()
    if not wid or "/" in wid or "\\" in wid or wid.startswith("."):
        raise ValueError("世界 id 不合法")
    return wid


def switch_world(world_id: str) -> dict:
    wid = _safe_id(world_id)
    meta = atlas.read_world_meta(world_root() / wid)
    if not meta:
        return {"ok": False, "error": f"资料库里没有「{wid}」"}
    set_current(wid)
    return {"ok": True, "id": wid, "meta": meta}


def delete_world(world_id: str) -> dict:
    wid = _safe_id(world_id)
    d = world_root() / wid
    meta = atlas.read_world_meta(d)
    if not meta:
        return {"ok": False, "error": f"资料库里没有「{wid}」"}
    if current_world_id() == wid:
        return {"ok": False, "error": "这个正在用，先切到别的世界再删"}
    for f in d.iterdir():
        f.unlink(missing_ok=True)
    d.rmdir()
    return {"ok": True, "id": wid}


# ──────────────────────────── 面板状态 ────────────────────────────


def _is_stale(meta: dict) -> bool:
    """资料库是不是过期了：当初读的那些文件，现在 mtime/size 变了。

    老数据没有 `sources` 字段，一律当"不过期"——宁可少报，不误报。
    """
    src = meta.get("sources") or []
    if not src:
        return False
    for ent in src:
        p = ent.get("path") or ""
        if not p:
            continue
        try:
            st = Path(p).stat()
        except OSError:
            return True          # 文件没了，肯定过期
        if st.st_size != ent.get("size") or int(st.st_mtime) != ent.get("mtime"):
            return True
    return False


def snapshot(game_dir_override: str = "") -> dict:
    """一次性给全前端要的东西。"""
    game = detect_game(game_dir_override)
    g0 = (game.get("game_dirs") or [None])[0]
    worlds = []
    cur = current_world_id()
    for meta in atlas.list_worlds(world_root()):
        wid = str(meta.get("id") or "")
        mods = _mod_list(meta.get("mods")) or _mod_list(meta.get("mod_names"))
        worlds.append({
            "id": wid,
            "label": ("原版" if not mods else " + ".join(m["name"] for m in mods)),
            "mod_names": [m["name"] for m in mods],
            "mod_state": world_mod_state(meta, g0),
            "game_version": meta.get("game_version") or "",
            "provinces": meta.get("provinces") or 0,
            "states": meta.get("states") or 0,
            "countries": meta.get("countries") or 0,
            "cities": meta.get("cities") or 0,
            "adjacency": meta.get("adjacency") or 0,
            "built_at": meta.get("built_at") or "",
            "build_seconds": meta.get("build_seconds") or 0,
            "warnings": meta.get("warnings") or [],
            "stale": _is_stale(meta),
            "current": wid == cur,
        })
    # 启用了但读不进来的 mod：这才是用户真会看到的"缺 mod"来源之一，
    # 必须原样说出来（世界 id 是按 mod 集合算的，少一个就是另一个世界）
    try:
        skipped = atlas.discover_mods_report(Path(g0["dir"]))["skipped"] if g0 else []
    except Exception:  # noqa: BLE001
        skipped = []
    return {
        "ok": True,
        "game": game,
        "worlds": worlds,
        "current": cur,
        "skipped": skipped,
        "build": progress(),
        "atlas_dir": str(world_root()),
    }


# ──────────────────────── 开始引导（启动闸门） ────────────────────────
#
# 用户要的流程：**开游戏 → 面板里选读哪个存档 → 进度条注入代理 → 全绿才能用**。
#
# 为什么要有这个闸门：以前第一次用的时候各步散着来——先要体检看代理注没注，
# 再去选存档，再去建世界，任何一步失败都只在某个工具里冒一句，用户根本不知道
# "我现在到底能不能用"。这里把四件事串成一次带进度的启动，**没跑完就不让用**。
#
# PRC_2020（TFR 那局）实测：存档 116 MB，全量解析 33 秒 —— 这种长度放进工具里
# 必然撞穿宿主 30 秒看门狗。所以启动流程跑在后台线程，前端轮询进度，
# 不在任何一次工具调用里做重活。

_STARTUP: dict = {
    "running": False,
    "ok": False,
    "ready": False,
    "percent": 0.0,
    "phase": "",
    "steps": [],          # [{name, ok, note}] 已完成的步骤
    "error": "",
    "save": "",
    "save_label": "",
    "game_dir": "",
    "world": "",
    "agent": "",
    "warnings": [],
    "started": 0.0,
    "finished": 0.0,
}
_START_LOCK = threading.Lock()
_START_FILE = "startup.json"


def _startup_path() -> Path:
    return config.data_dir() / _START_FILE


def _startup_set(**kw) -> None:
    with _START_LOCK:
        _STARTUP.update(kw)


def _startup_step(name: str, ok: bool, note: str = "") -> None:
    with _START_LOCK:
        _STARTUP["steps"] = list(_STARTUP.get("steps") or []) + [
            {"name": name, "ok": bool(ok), "note": str(note or "")}]


def startup_ready() -> bool:
    """**门禁**：只有一次完整成功的启动之后才允许用工具。

    从磁盘读：插件重载后闸门状态得还在，否则用户刚启动完、一重载又要重来。
    """
    with _START_LOCK:
        if _STARTUP.get("ready"):
            return True
    try:
        raw = json.loads(_startup_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(raw.get("ready"))


def startup_status() -> dict:
    """当前闸门状态。前端每次进来先问这个，决定是显示引导还是直接用。"""
    with _START_LOCK:
        cur = dict(_STARTUP)
    try:
        saved = json.loads(_startup_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    if not cur.get("ready") and saved.get("ready"):
        # 磁盘上有"已完成"的记录，但内存里没有（刚重载）——以磁盘为准，
        # 顺手把内存补上，免得面板显示"未就绪"却能用。
        with _START_LOCK:
            _STARTUP.update({
                "ready": True, "ok": True, "percent": 100.0, "phase": "就绪",
                "save": saved.get("save", ""),
                "save_label": saved.get("save_label", ""),
                "game_dir": saved.get("game_dir", ""),
                "world": saved.get("world", ""),
                "agent": saved.get("agent", ""),
            })
            cur = dict(_STARTUP)
    return {
        "ok": True,
        "ready": bool(cur.get("ready")),
        "running": bool(cur.get("running")),
        "percent": float(cur.get("percent") or 0.0),
        "phase": cur.get("phase") or "",
        "steps": cur.get("steps") or [],
        "error": cur.get("error") or "",
        "save": cur.get("save") or "",
        "save_label": cur.get("save_label") or "",
        "game_dir": cur.get("game_dir") or "",
        "world": cur.get("world") or "",
        "agent": cur.get("agent") or "",
        "warnings": cur.get("warnings") or [],
    }


def _s(value: object) -> str:
    """None 安全的字符串化。面板入口拿到的是前端传来的任意值，别假设类型。"""
    return "" if value is None else str(value)


def _save_dir_label(d: Path) -> str:
    """存档目录的短标签，只为了让人一眼分清"这份档在哪个目录里"。

    一台机器上常有几个都像样的存档目录（便携版自己的、Documents 里的、
    某个盘根目录的重定向残留），文件名又大量重名（autosave、PRC_xxx），
    不给标签就只能靠猜。
    """
    parts = list(Path(d).parts)
    idx = -1
    for i, p in enumerate(parts):
        if str(p).lower() == "paradox interactive":
            idx = i
            break
    base = parts[idx - 1] if idx > 0 else (parts[-1] if parts else str(d))
    drive = parts[0] if parts and len(str(parts[0])) <= 3 else ""
    low = str(base).lower()
    if low == "documents":
        return "文档目录"
    return f"{base}（{drive}）" if drive else str(base)


def _save_dirs(game_dir: str) -> list[Path]:
    """要扫哪些目录。给了游戏目录就先用它的，再补上自动探测到的。"""
    dirs: list[Path] = []
    if game_dir:
        try:
            from . import atlas as _atlas
            u = _atlas.game_user_dir(Path(game_dir))
            if u is not None:
                dirs.append(Path(u) / "save games")
        except Exception:  # noqa: BLE001 给错目录也不能让列表空着
            pass
    try:
        dirs.extend(Path(x) for x in config.detect_save_dirs())
    except Exception:  # noqa: BLE001
        pass
    seen: set[str] = set()
    out: list[Path] = []
    for d in dirs:
        try:
            key = str(Path(d).resolve()).lower()
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(Path(d))
    return out


def startup_saves(game_dir: str = "", limit: int = 200) -> dict:
    """列出能读的存档，给开始页挑。**只读 8 KB 文件头，不解析存档**。

    0.12.1 修的两处：
    1. 以前 `len(out) >= limit` 的判断写在**每个目录的循环里**，第一个目录
       （便携版那个，实测 80 份）就把 40 个名额吃满了，另外两个目录（36 + 13 份）
       一份都列不出来 —— 用户看到的就是"扫不到存档"。
    2. 现在先把所有目录的文件收齐、按 mtime 全局排序、再截断，并且带上目录标签。
    """
    t0 = time.perf_counter()
    rows: list[dict] = []
    dir_rows: list[dict] = []
    for d in _save_dirs(_s(game_dir).strip()):
        if not Path(d).is_dir():
            continue
        label = _save_dir_label(Path(d))
        n_here = 0
        try:
            files = list(Path(d).glob("*.hoi4"))
        except OSError:
            files = []
        for f in files:
            try:
                st = f.stat()
            except OSError:
                continue
            n_here += 1
            try:
                h = save_meta.head_meta(f)
            except Exception as exc:  # noqa: BLE001 单个档坏了不能拖垮列表
                h = {"error": f"{type(exc).__name__}: {exc}"}
            fmt = str(h.get("format") or "")
            err = ""
            if h.get("error"):
                err = str(h["error"])
            elif not h.get("player"):
                err = "头部没读到玩家国，可能不是完整存档"
            rows.append({
                "path": str(f),
                "name": f.name,
                "dir": str(d),
                "dir_label": label,
                "player": h.get("player") or "",
                "date_text": h.get("date_text") or "",
                "version": h.get("version_num") or "",
                "format": fmt,
                "binary": fmt == "binary",
                "size_mb": round(st.st_size / 1024 / 1024, 1),
                "mtime": st.st_mtime,
                "error": err,
            })
        dir_rows.append({"dir": str(d), "label": label, "count": n_here})

    rows.sort(key=lambda x: -(x.get("mtime") or 0))
    total = len(rows)
    cap = max(1, int(limit))
    out = rows[:cap]
    return {
        "ok": True,
        "saves": out,
        "count": len(out),
        "total": total,
        "truncated": total > len(out),
        "dirs": dir_rows,
        "current": (current_world_id() or ""),
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
    }


# ── 解析选中的那一份（点中之后才跑，慢活） ──────────────
#
# 为什么单独一步：列存档只读 8 KB 文件头，快到不用等；真正"这一局是谁、哪一年、
# 多少个师"必须整份解析，116 MB 的档要 30 秒上下 —— 这种长度必须在后台线程跑
# （宿主对单次工具调用有 30 秒看门狗）。所以流程拆成：先列 → 点一份 → 解析 → 再接上。

_PARSE: dict = {
    "running": False,
    "ok": False,
    "percent": 0.0,
    "phase": "",
    "error": "",
    "save": "",
    "info": {},
    "seconds": 0.0,
    "at": 0.0,
}
_PARSE_LOCK = threading.Lock()


def startup_parse_progress() -> dict:
    with _PARSE_LOCK:
        return dict(_PARSE)


def startup_parse(save_path: str, game_dir: str = "") -> dict:
    """解析选中的存档（后台线程，立刻返回）。进度看 startup_parse_progress。"""
    sp = _s(save_path).strip()
    if not sp or not Path(sp).is_file():
        return {"ok": False, "error": "没选存档，或者这个文件不在了"}
    with _PARSE_LOCK:
        if _PARSE.get("running"):
            return {"ok": False, "error": "上一份还在解析，等它跑完"}
        _PARSE.update({
            "running": True, "ok": False, "percent": 0.0, "phase": "准备",
            "error": "", "save": sp, "info": {}, "seconds": 0.0, "at": 0.0,
        })
    threading.Thread(target=_parse_runner, args=(sp, _s(game_dir).strip()),
                     name="hoi4-parse", daemon=True).start()
    return {"ok": True, "started": True}


def _parse_runner(save_path: str, game_dir: str) -> None:
    def put(**kw) -> None:
        with _PARSE_LOCK:
            _PARSE.update(kw)

    def bad(phase: str, msg: str) -> None:
        put(running=False, ok=False, phase=phase, error=msg, at=time.time())

    started = time.time()
    sp = Path(save_path)
    try:
        put(percent=6.0, phase="读文件头")
        try:
            head = save_meta.head_meta(sp)
        except Exception as exc:  # noqa: BLE001
            return bad("读文件头", f"头部读不了（{type(exc).__name__}: {exc}）")
        if head.get("error"):
            return bad("读文件头", str(head["error"]))
        # 二进制档（HOI4bin）从 0.9.12 起就能直读（pdx_parser → pdx_binary），
        # 所以这里不拦。真正解析不了会在下面 load_state 那一步如实报出来。
        is_binary = (head.get("format") or "") == "binary"

        put(percent=12.0, phase="找游戏目录")
        game: Path | None = None
        if game_dir:
            cand = Path(game_dir)
            if cand.is_dir():
                game = cand
        if game is None:
            try:
                dirs = [Path(x) for x in config.detect_game_dirs()]
            except Exception:  # noqa: BLE001
                dirs = []
            if head.get("version_num") and dirs:
                best = config.pick_game_dir(dirs, str(head.get("version_num")))
                game = best or (dirs[0] if dirs else None)
            else:
                game = dirs[0] if dirs else None

        put(percent=20.0,
            phase=f"解析存档（{round(sp.stat().st_size / 1048576, 1)} MB，"
                  f"大档要 30 秒上下）")
        try:
            from . import save_state as _ss
            state = _ss.load_state(sp, game, config.data_dir() / "cache_parse")
            put(percent=84.0, phase="整理国家和部队")
            snap = state.snapshot()
        except Exception as exc:  # noqa: BLE001
            import traceback as _tb
            print("[parse]", _tb.format_exc())
            return bad("解析存档", f"解析失败（{type(exc).__name__}: {exc}）")

        meta = snap.get("meta") or {}
        army = snap.get("army") or {}
        tot: dict = {}
        try:
            from . import localisation as _loc
            from . import oob as _oob
            used = state.game_dir or game
            loc = _loc.load_localisation(used, config.data_dir() / "cache_parse")
            oob = _oob.build(state.root, used, loc)
            tot = oob.get("totals") or {}
        except Exception:  # noqa: BLE001 编制组不出来不影响"这是哪一局"
            tot = {}

        info = {
            "save": str(sp),
            "name": sp.name,
            "player": meta.get("player") or head.get("player") or "",
            "player_name": meta.get("player_name") or "",
            "date_text": meta.get("date_text") or head.get("date_text") or "",
            "save_version": meta.get("save_version") or head.get("version_num") or "",
            "game_version": meta.get("game_version") or "",
            "states": meta.get("state_count") or 0,
            "countries": meta.get("country_count") or 0,
            "divisions": tot.get("divisions") or army.get("师总数") or 0,
            "armies": tot.get("armies") or 0,
            "army_groups": tot.get("army_groups") or 0,
            "theatres": tot.get("theatres") or 0,
            "moving": army.get("行军中") or 0,
            "weak": army.get("缺编严重") or 0,
            "game_dir": str(game or ""),
            "size_mb": round(sp.stat().st_size / 1048576, 1),
            "binary": is_binary,
        }
        put(percent=100.0, phase="解析完成", running=False, ok=True, error="",
            info=info, seconds=round(time.time() - started, 1), at=time.time())
    except Exception as exc:  # noqa: BLE001 后台线程不能静默死
        import traceback as _tb
        print("[parse]", _tb.format_exc())
        bad("未预期错误", f"{type(exc).__name__}: {exc}")


def startup_run(save_path: str, game_dir: str = "") -> dict:
    """开始一次启动流程（后台线程跑，立刻返回）。"""
    with _START_LOCK:
        if _STARTUP.get("running"):
            return {"ok": False, "error": "上一次启动还没跑完"}
        _STARTUP.update({
            "running": True, "ok": False, "ready": False, "percent": 0.0,
            "phase": "准备", "steps": [], "error": "", "warnings": [],
            "save": str(save_path or ""), "save_label": "",
            "game_dir": str(game_dir or ""), "world": "", "agent": "",
            "started": time.time(), "finished": 0.0,
        })
    threading.Thread(target=_startup_runner,
                     args=(str(save_path or ""), str(game_dir or "")),
                     name="hoi4-startup", daemon=True).start()
    return {"ok": True, "started": True}


def _wait_game_proc(probe=None, wait: float = 15.0, interval: float = 0.8,
                    tick=None) -> dict:
    """等游戏进程出现，返回 `save_meta.game_process()` 那个字典；等不到返回 {}。

    **判据是 pid，不是 "running"**。`game_process()` 返回的是
    `{pid, exe, started_at, game_dir, game_version}`，**根本没有 running 这个键**。
    0.12.5 之前这里写的是 `proc.get("running")`，恒为 None —— 游戏明明开着，
    开始引导也一定停在「等游戏进程：hoi4.exe 没在跑」，后面四步一步都走不到。
    这是用户报「游戏打开的时候显示检测不到 hoi4.exe」的真因。

    为什么不带缓存：`game_process_cached()` 有 10 秒 TTL，用户刚开游戏就点开始，
    缓存里还是空的，又会白报一次"没在跑"。这里每次直接枚举进程（toolhelp，1 ms 级）。

    probe / interval / tick 都是给离线回归留的注入口（`_p199` 用假的 probe 跑）。
    """
    probe = probe or save_meta.game_process
    deadline = time.time() + max(0.0, wait)
    started = time.time()
    while True:
        try:
            proc = probe() or {}
        except Exception:  # noqa: BLE001 探测失败只等于"还没看到"，不该炸掉整条流程
            proc = {}
        if int(proc.get("pid") or 0) > 0:
            return proc
        left = deadline - time.time()
        if left <= 0:
            return {}
        if tick:
            try:
                tick(time.time() - started)
            except Exception:  # noqa: BLE001
                pass
        time.sleep(min(interval, max(0.05, left)))


def _startup_runner(save_path: str, game_dir: str) -> None:
    """四步：找游戏 → 注入代理 → 校验存档 → 对上世界。任一步失败就停。"""
    def bad(phase: str, msg: str) -> None:
        _startup_set(running=False, ok=False, ready=False, phase=phase,
                     error=msg, finished=time.time())

    try:
        # ── 1. 游戏目录 ──
        _startup_set(percent=4.0, phase="找游戏目录")
        game = Path(game_dir) if game_dir else None
        if game is None or not game.is_dir():
            try:
                dirs = list(config.detect_game_dirs())
            except Exception:  # noqa: BLE001
                dirs = []
            game = dirs[0] if dirs else None
        if game is None or not game.is_dir():
            _startup_step("找游戏目录", False, "没找到")
            return bad("找游戏目录", "没找到游戏目录。点「手动指定」选到 Hearts of Iron IV 那一层。")
        _startup_set(game_dir=str(game), percent=10.0)
        _startup_step("找游戏目录", True, str(game))

        # ── 2. 游戏进程 ──
        # 「等」是真的等：最多 15 秒，等的时候进度条在 16%→24% 之间爬，
        # 用户可以在这一步去把游戏打开（以前是查一次，查不到立刻判死）。
        _startup_set(percent=16.0, phase="等游戏进程")

        def _tick(elapsed: float) -> None:
            _startup_set(percent=16.0 + min(8.0, elapsed),
                         phase=f"等游戏进程（已等 {int(elapsed)} 秒）")

        proc = _wait_game_proc(wait=15.0, tick=_tick)
        if not proc:
            _startup_step("等游戏进程", False, "这 15 秒里没看到 hoi4.exe")
            return bad("等游戏进程",
                       "没看到 hoi4.exe。先把游戏开到地图界面（读档或开新局），"
                       "再点「开始启动」重试。")
        _startup_set(percent=24.0)
        started_at = float(proc.get("started_at") or 0)
        when = ""
        if started_at > 0:
            when = "，启动于 " + time.strftime("%m-%d %H:%M:%S", time.localtime(started_at))
        _startup_step("等游戏进程", True, f"pid={proc.get('pid')}{when}")

        # ── 3. 版本 / 偏移 ──
        _startup_set(percent=26.0, phase="校验版本偏移")
        try:
            from . import livegame as _lg
            lg = _lg.LiveGame(config.data_dir(), log=lambda m: None)
            build = lg._build()               # noqa: SLF001 偏移表自检
            ver = config.game_dir_version(game)
            _startup_step("校验版本偏移", True,
                          f"游戏 {ver}，order_type={build.get('order_type')}")
        except Exception as exc:  # noqa: BLE001
            _startup_step("校验版本偏移", False, f"{type(exc).__name__}: {exc}")
            return bad("校验版本偏移",
                       f"偏移对不上（{type(exc).__name__}: {exc}）。"
                       f"多半是游戏版本和我这套偏移不一致，只能看不能动。")
        _startup_set(percent=36.0)

        # ── 4. 注入代理 ──
        _startup_set(percent=44.0, phase="注入代理")
        try:
            from . import nekoagent as _na
            ag = _na.ensure(wait=25.0)
            try:
                pong = ag.ping() if hasattr(ag, "ping") else ""
            finally:
                try:
                    ag.close()
                except Exception:  # noqa: BLE001
                    pass
            _startup_set(percent=58.0, agent=(pong or "已注入"))
            _startup_step("注入代理", True, pong or "已注入")
        except Exception as exc:  # noqa: BLE001
            _startup_step("注入代理", False, f"{type(exc).__name__}: {exc}")
            return bad("注入代理",
                       f"代理注不进去（{type(exc).__name__}: {exc}）。"
                       f"杀毒软件可能拦了 DLL；看插件日志里「注入」那几行。")

        # ── 5. 校验存档 ──
        _startup_set(percent=66.0, phase="校验存档")
        sp = Path(save_path) if save_path else None
        if sp is None or not sp.is_file():
            _startup_step("校验存档", False, "没选存档")
            return bad("校验存档", "还没选存档。在上面的列表里点一个。")
        try:
            head = save_meta.head_meta(sp)
        except Exception as exc:  # noqa: BLE001
            _startup_step("校验存档", False, f"{type(exc).__name__}: {exc}")
            return bad("校验存档", f"这个档读不了（{type(exc).__name__}: {exc}）。")
        if head.get("error") or not head.get("player"):
            _startup_step("校验存档", False, head.get("error") or "头部读不到玩家国")
            return bad("校验存档",
                       f"这个档读不了：{head.get('error') or '头部里没有玩家国'}。"
                       f"换一份，或者进游戏重新存一次档。")
        # 二进制档（HOI4bin）从 0.9.12 起能直读，不再拦；解析失败会在工具侧如实报。
        _startup_set(
            percent=82.0,
            save=str(sp),
            save_label=f"{head.get('player') or '?'} · "
                       f"{head.get('date_text') or head.get('date') or '?'}",
        )
        _startup_step("校验存档", True,
                      f"{head.get('player')} {head.get('date_text')}")

        # ── 6. 世界数据要跟当前 mod 集合对得上（对不上只提示，不拦） ──
        #
        # 这一处原来有两层坑，叠在一起就是用户看到的那句"莫名其妙缺 mod"：
        #
        #   坑一：`read_world_meta(...)` 是**裸名字**，而 panel 这个模块里
        #         根本没有它（别处写的都是 `atlas.read_world_meta`）→ NameError
        #   坑二：外层 `except Exception: meta = {}` 把这个 NameError 静默吞掉
        #
        # 于是 `meta` 永远是空字典 → 世界的 mod 清单永远是空集 →
        # 只要启用了任何一个 mod，`want - have` 就非空 → 无条件报"缺 mod：xxx"。
        # 世界实际上好好的。0.12.0 起就是这样，只是没人走到第 6 步。
        #
        # 现在：读 meta 走 `atlas.read_world_meta`，异常只吞 OSError；
        # 比较换成 `world_mod_state`（归一化 key，叫法不同不算缺）；
        # 真对不上也只是**提示**，不判红 —— 世界数据照样能用，只是地名可能不准。
        _startup_set(percent=88.0, phase="核对世界数据")
        warns: list[str] = []
        cur = current_world_id()
        meta = {}
        try:
            if cur:
                meta = atlas.read_world_meta(world_root() / cur) or {}
        except OSError:  # noqa: BLE001
            meta = {}
        try:
            enabled = [{"name": m.name, "path": str(m.path)}
                       for m in atlas.discover_mods(game)]
        except Exception:  # noqa: BLE001
            enabled = []
        st = world_mod_state(meta, {"mods": enabled})
        if not cur:
            warns.append("还没有任何世界数据 —— 到「世界资料库」页读一份，"
                         "否则地名/邻接会退回原版快照。")
            _startup_step("核对世界数据", True,
                          "还没有世界数据（不影响启动，地名退回原版）")
        elif not st["same"]:
            bits = []
            if st["missing"]:
                bits.append("世界没读进去：" + "、".join(st["missing"]))
            if st["extra"]:
                bits.append("世界多出来：" + "、".join(st["extra"]))
            detail = "；".join(bits)
            world_side = " + ".join(st["world"]) or "原版"
            now_side = " + ".join(st["enabled"]) or "原版"
            warns.append(
                f"当前世界（{cur}）是按「{world_side}」建的，"
                f"你现在启用的是「{now_side}」。{detail}。"
                f"不影响启动，但省名/州名可能对不上——要准就到「选世界」按现在这组 mod 重读一遍。"
            )
            _startup_step("核对世界数据", True,
                          f"{cur}（{meta.get('provinces')} 省）· {detail}")
        else:
            _startup_step("核对世界数据", True,
                          f"{cur}（{meta.get('provinces')} 省）")

        # ── 7. 就绪 ──
        _startup_set(percent=100.0, phase="就绪", running=False, ok=True,
                     ready=True, world=cur or "", warnings=warns,
                     finished=time.time())
        try:
            _startup_path().parent.mkdir(parents=True, exist_ok=True)
            _startup_path().write_text(json.dumps({
                "ready": True, "save": str(sp),
                "save_label": _STARTUP.get("save_label") or "",
                "game_dir": str(game), "world": cur or "",
                "agent": _STARTUP.get("agent") or "",
                "at": time.time(),
            }, ensure_ascii=False), encoding="utf-8")
        except Exception:  # noqa: BLE001 落盘失败不影响本次使用
            pass
    except Exception as exc:  # noqa: BLE001 兜底：后台线程不能静默死
        import traceback as _tb
        _startup_set(running=False, ok=False, ready=False, phase="失败",
                     error=f"{type(exc).__name__}: {exc}",
                     finished=time.time())
        _startup_step("未预期错误", False, f"{type(exc).__name__}: {exc}")
        print("[startup]", _tb.format_exc())


def startup_progress() -> dict:
    with _START_LOCK:
        return dict(_STARTUP)


def startup_reset() -> dict:
    """把闸门关掉（换游戏/换存档时用）。"""
    with _START_LOCK:
        if _STARTUP.get("running"):
            return {"ok": False, "error": "正在启动中，等它跑完"}
        _STARTUP.update({
            "running": False, "ok": False, "ready": False, "percent": 0.0,
            "phase": "", "steps": [], "error": "", "save": "",
            "save_label": "", "world": "", "agent": "", "warnings": [],
        })
    try:
        _startup_path().unlink()
    except OSError:
        pass
    return {"ok": True, "reset": True}

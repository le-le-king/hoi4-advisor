# dll/

这里放的是**代理 DLL**（neko_hoi4_agent），不是老的桥接 DLL（neko_hoi4_bridge
已经退役，别再找它）。

| 文件 | 说明 |
|---|---|
| `neko_hoi4_agent.c` | 代理源码：进程内读写内存 + 窗口过程钩子在**游戏主线程**调引擎函数 |
| `neko_hoi4_agent.dll` | 上面这份源码的产物，插件运行时注入 hoi4.exe（TCP 127.0.0.1:7801） |
| `_new/neko_hoi4_agent.dll` | 编译暂存位。游戏开着时源码目录和安装目录的 DLL 都可能被锁，`build_and_install.py` 会优先从这里取（`_prefer_staged_dll`） |
| `neko_hoi4_agent_r*.dll` / `.pdb` / `.lib` | 历史版本号副本 / 调试符号，**都不打进插件包** |

## 协议（一行一条 ASCII）

```
PING                    -> OK pong <pid> <base>
VER                     -> OK <版本串> <编译时间>     （体检用，0.5.1+）
BASE / MAIN / CURSOR    -> 基址 / 主线程信息 / 鼠标坐标
RD <addr> <n>           -> OK <hex>          （地址 HEX、长度 DEC，别混）
WR <addr> <hex>         -> OK <n>
SCAN/SCANALL/REGIONS    -> 全内存扫描
CALL <fn> <a1..a4>      -> OK <rax>          （主线程，四参）
CALL6 <fn> <a1..a6>     -> OK <rax>          （主线程，六参，0.6.0+）
CALLF <fn> <f1> <a2..>  -> OK <rax>          （首参走 xmm0）
HWBP / BP               -> 硬禁用（断点杀死游戏进程，2026-11-07 定案）
```

**CALL6 为什么存在**：`COrderNewRootCommand` 构造函数（RVA `0x15ced70`，
画线的正身）在 rcx..r9 之外还要两个栈参（u32 `0x3e8` 和 arg6 包装数组），
四参 CALL 装不下。它和 CALL 共用同一个单槽 job + VEH 崩溃护栏，`uses6`
标记选六参 thunk。引擎画线序列在 Python 侧 `frontdraw.py`，DLL 不硬编码
任何游戏地址。

## 重新编译

```bash
# zig 的默认缓存在 %LOCALAPPDATA%\zig，沙箱环境可能写不进去；
# 把缓存指到工作区内（2026-11-28 实测）
export ZIG_LOCAL_CACHE_DIR="Q:/neko开发/.zig-cache"
export ZIG_GLOBAL_CACHE_DIR="Q:/neko开发/.zig-cache/global"

Q:/neko开发/.venv/Lib/site-packages/ziglang/zig.exe cc \
  -target x86_64-windows-gnu -shared -O2 \
  -o _new/neko_hoi4_agent.dll neko_hoi4_agent.c \
  -lws2_32 -luser32 -lkernel32

cp _new/neko_hoi4_agent.dll neko_hoi4_agent.dll   # 源码目录同步，防旧版残留
```

编译后产生的 `.lib` / `.pdb` 不要打进插件包（~1 MB，纯调试符号）。
改了 DLL 必须让用户**完全退出游戏再开**，旧代理还驻在游戏进程里卸不掉。

"""读事件弹窗（0.17.2）：盯着游戏画面，画面上冒出一大块新东西就 OCR 它，读出标题/正文/选项。

为什么用 OCR：事件弹窗在引擎里的结构没有逆向过（没有偏移），但它在屏幕上就是一块文字——
截图 + 本地 OCR（rapidocr，模型随 asrlib 带）就能读。顺带能读决议弹窗、提示框。

怎么判断「冒出了弹窗」：每 2.5 秒截一帧，缩小 4 倍跟上一帧比，变化区域的外接框足够大
（≥ 6% 画面、宽 ≥ 25%）又没大到像在拖地图（< 60%）才 OCR 那一块；至少两行字才算。
同一段文字 20 分钟内只报一次。选项 = 弹窗最下面几行短文字（事件按钮就长这样）。

`pick(option)`：在最近一次读到的弹窗里找包含这段文字的那一行，按它框的中心点一下
（UiDriver.click_at，PostMessage 通道，不抢前台）。只动玩家自己的鼠标，不改内存。
"""

from __future__ import annotations

import hashlib
import threading
import time

from . import screen

MIN_LINES = 2
MIN_CHARS = 12
DEDUPE_SECONDS = 1200.0


class EventWatcher(threading.Thread):
    def __init__(self, log=None, on_popup=None, interval: float = 2.5, enabled: bool = True) -> None:
        super().__init__(daemon=True, name="hoi4-events")
        self._log = log or (lambda msg: None)
        self._on_popup = on_popup
        self._interval = max(1.0, float(interval))
        self._enabled = bool(enabled)
        self._stop_evt = threading.Event()
        self._engine = None
        self._engine_error = ""
        self._prev_small = None      # 上一帧缩小后的灰度图（numpy 数组）
        self._lock = threading.Lock()
        self._latest: dict | None = None
        self._seen: dict[str, float] = {}
        self._last_popup_at = 0.0
        self._stats = {"frames": 0, "ocr": 0, "popups": 0, "last_ms": 0}
        self.hwnd_provider = None      # callable() -> int（给游戏窗口句柄）

    # ── 对外 ────────────────────────────────────

    def set_enabled(self, on: bool) -> None:
        self._enabled = bool(on)
        if not on:
            self._prev_small = None

    def stop(self) -> None:
        self._stop_evt.set()

    def latest(self) -> dict | None:
        with self._lock:
            return dict(self._latest) if self._latest else None

    def status(self) -> dict:
        return {"enabled": self._enabled, "engine": bool(self._engine), "engine_error": self._engine_error,
                "latest_at": (self._latest or {}).get("at"), "stats": dict(self._stats),
                "alive": self.is_alive()}

    def pick(self, option: str) -> dict:
        """在最近一次弹窗里点包含这段文字的那一行。"""
        lat = self.latest()
        if not lat:
            return {"ok": False, "error": "还没读到过弹窗"}
        want = (option or "").strip()
        rows = [r for r in lat["lines"] if want and want in r["text"]]
        if not rows:
            return {"ok": False, "error": f"弹窗里没有含「{want}」的选项",
                    "options": [r["text"] for r in lat["lines"]]}
        row = rows[-1]              # 同名多处取最下面的（按钮在下方）
        return {"ok": True, "text": row["text"], "x": row["cx"], "y": row["cy"]}

    # ── OCR 引擎 ────────────────────────────────

    def _ocr(self, bgr) -> list[dict]:
        import numpy as np  # noqa: PLC0415  延迟导入：没装 numpy 的环境照样能 import 本模块

        if self._engine is None:
            try:
                from rapidocr import RapidOCR  # asr.py 已把 asrlib 放进 sys.path

                self._engine = RapidOCR()
                self._log("事件 OCR 引擎已加载（rapidocr）")
            except Exception as exc:  # noqa: BLE001
                self._engine_error = f"{type(exc).__name__}: {exc}"
                raise RuntimeError(self._engine_error) from None
        res = self._engine(bgr)
        out: list[dict] = []
        txts = getattr(res, "txts", None)
        if txts is None:
            return out
        scores = getattr(res, "scores", None)
        boxes = getattr(res, "boxes", None)
        for i, t in enumerate(txts):
            score = float(scores[i]) if scores is not None and i < len(scores) else 1.0
            if score < 0.6 or not str(t).strip():
                continue
            box = np.asarray(boxes[i])
            x0, y0 = int(box[:, 0].min()), int(box[:, 1].min())
            x1, y1 = int(box[:, 0].max()), int(box[:, 1].max())
            out.append({"text": str(t).strip(), "score": round(score, 2),
                        "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                        "cx": (x0 + x1) // 2, "cy": (y0 + y1) // 2, "h": y1 - y0})
        out.sort(key=lambda r: (r["y0"], r["x0"]))
        return out

    # ── 主循环 ──────────────────────────────────

    def run(self) -> None:
        while not self._stop_evt.is_set():
            if self._stop_evt.wait(self._interval):
                break
            if not self._enabled or self._on_popup is None:
                continue
            try:
                self._tick()
            except Exception as exc:  # noqa: BLE001 盯画面的线程不能死
                self._log(f"事件 OCR 出错：{type(exc).__name__}: {exc}")
                self._prev_small = None

    def _tick(self) -> None:
        hwnd = self.hwnd_provider() if self.hwnd_provider else 0
        if not hwnd:
            self._prev_small = None
            return
        shot = screen.grab(hwnd)
        if shot is None or shot.w < 200 or shot.h < 200:
            self._prev_small = None
            return
        self._stats["frames"] += 1
        import numpy as np  # noqa: PLC0415

        buf = np.frombuffer(shot.buf, dtype=np.uint8)
        frame = buf.reshape(shot.h, shot.w, 4)
        small = frame[::4, ::4, :3].mean(axis=2)
        prev = self._prev_small
        self._prev_small = small
        if prev is None or prev.shape != small.shape:
            return
        mask = np.abs(small - prev) > 40
        frac = float(mask.mean())
        if frac < 0.004 or frac > 0.6:
            return
        rows = np.where(mask.any(axis=1))[0]
        cols = np.where(mask.any(axis=0))[0]
        if rows.size == 0 or cols.size == 0:
            return
        y0, y1 = int(rows[0]) * 4, (int(rows[-1]) + 1) * 4
        x0, x1 = int(cols[0]) * 4, (int(cols[-1]) + 1) * 4
        area = (x1 - x0) * (y1 - y0)
        if area < 0.06 * shot.w * shot.h or (x1 - x0) < 0.25 * shot.w or (y1 - y0) < 0.12 * shot.h:
            return
        pad = 24
        cx0, cy0 = max(0, x0 - pad), max(0, y0 - pad)
        cx1, cy1 = min(shot.w, x1 + pad), min(shot.h, y1 + pad)
        crop = frame[cy0:cy1, cx0:cx1, :3].copy()        # BGRA → BGR
        t0 = time.time()
        rows_ocr = self._ocr(crop)
        self._stats["ocr"] += 1
        self._stats["last_ms"] = int((time.time() - t0) * 1000)
        for r in rows_ocr:                                # 框坐标换回整窗客户区
            for k in ("x0", "x1", "cx"):
                r[k] += cx0
            for k in ("y0", "y1", "cy"):
                r[k] += cy0
        text_all = "".join(r["text"] for r in rows_ocr)
        if len(rows_ocr) < MIN_LINES or len(text_all) < MIN_CHARS:
            return
        key = hashlib.sha1(text_all.encode("utf-8", "replace")).hexdigest()[:16]
        now = time.time()
        self._seen = {k: v for k, v in self._seen.items() if now - v < DEDUPE_SECONDS}
        popup = self._classify(rows_ocr, (cx0, cy0, cx1, cy1), shot.w, shot.h)
        with self._lock:
            self._latest = popup
        if key in self._seen:
            return
        self._seen[key] = now
        if now - self._last_popup_at < 8.0 and self._last_popup_at:
            return                                      # 两次弹窗挨得太近：当同一张的抖动
        self._last_popup_at = now
        self._stats["popups"] += 1
        self._log(f"读到弹窗：{popup['title']}｜选项：{'、'.join(popup['options']) or '（没认出）'}"
                  f"（OCR {self._stats['last_ms']} ms）")
        try:
            self._on_popup(popup)
        except Exception as exc:  # noqa: BLE001
            self._log(f"弹窗回调出错：{type(exc).__name__}: {exc}")

    @staticmethod
    def _classify(rows: list[dict], bbox: tuple[int, int, int, int], w: int, h: int) -> dict:
        """标题 = 最上面那行（字最大）；选项 = 弹窗最下面的短行；其余是正文。

        怎么认选项（事件的按钮）：又短（≤30 字）、又在正文下面，而且**不跟正文左对齐**
        ——钢铁雄心4 的正文靠左、按钮居中，按钮的左边比正文的左边缩进得多。没有长正文
        可当参照时退回「和上一行隔得很开」的规矩。
        """
        title = rows[0]["text"] if rows else ""
        if len(rows) >= 2 and rows[1]["h"] > rows[0]["h"] * 1.15 and rows[1]["y0"] - rows[0]["y1"] < 12:
            title = rows[1]["text"]
        long_rows = [r for r in rows if len(r["text"]) > 24]
        margin = None
        if long_rows:
            xs = sorted(r["x0"] for r in long_rows)
            margin = xs[len(xs) // 2]
        options: list[str] = []
        opt_rows: list[dict] = []
        for i in range(len(rows) - 1, -1, -1):
            r = rows[i]
            if r["text"] == title or len(r["text"]) > 30:
                break
            if margin is not None:
                is_opt = (r["x0"] - margin) > 40
            else:
                prev = rows[i - 1] if i > 0 else None
                is_opt = prev is None or (r["y0"] - prev["y1"]) >= 1.5 * max(r["h"], 1)
            if not is_opt:
                break
            options.append(r["text"])
            opt_rows.append(r)
            if len(options) >= 4:
                break
        options.reverse()
        opt_rows.reverse()
        opt_set = {id(r) for r in opt_rows}
        body = [r["text"] for r in rows if r["text"] != title and id(r) not in opt_set]
        return {"title": title, "body": body, "options": options,
                "lines": rows, "bbox": list(bbox), "window": [w, h], "at": time.time()}

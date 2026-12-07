# -*- coding: utf-8 -*-
"""本地 HTTP 服务：静态页面 + SSE 流式 Agent + 文件浏览 + 会话持久化。"""
import base64
import json
import os
import socket
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import agent, llm

APP_NAME = "DGX R1 Agent Studio"
VERSION = "1.2.0"

DATA_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"),
                        "DGX-R1-Agent-Studio")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
SESS_PATH = os.path.join(DATA_DIR, "sessions.json")

DEFAULT_SYSTEM_NOTE = ""

WEB_DIR = None          # 由 main.py 注入
# ---------------------------------------------------------------------------
# 并发模型（v1.1 重构）
#   旧实现：_BUSY 一把全局锁 + 一个全局 _STOP，整个进程同时只允许一条对话流，
#           且「停止」会把所有会话一起停掉 —— 这就是"不能并行"的全部原因。
#   新实现：每个会话一个独立任务（自带 stop 事件），另加 N 个并发槽 + FIFO 排队。
#           * 同一会话仍串行（否则 SSE 会串内容），不同会话完全并行
#           * 槽满时先排队并推 queued 事件，而不是直接 429 拒绝
#           * 停止只影响目标会话
# ---------------------------------------------------------------------------
MAX_PARALLEL = int(os.environ.get("DGX_MAX_PARALLEL") or 4)
_TASK_MU = threading.Lock()
_TASKS = {}                     # sid -> {"stop": Event, "status": "queued"/"running",
                                #         "model": str, "title": str, "started": ts,
                                #         "queued_at": ts, "round": int}
_SLOTS = threading.Semaphore(MAX_PARALLEL)
_STOP = threading.Event()       # 仅保留给"停止全部"与旧调用点兜底
_BUSY = threading.Lock()        # 已废弃，保留名字避免外部引用报错


def _task_register(sid, model, title):
    """占坑；同一会话已有任务则返回 None（该会话串行）。"""
    with _TASK_MU:
        if sid in _TASKS:
            return None
        ev = threading.Event()
        _TASKS[sid] = {"stop": ev, "status": "queued", "model": model,
                       "title": title, "started": time.time(),
                       "queued_at": time.time(), "round": 0}
        return _TASKS[sid]


def _task_set_status(sid, status):
    with _TASK_MU:
        if sid in _TASKS:
            _TASKS[sid]["status"] = status


def _task_unregister(sid):
    with _TASK_MU:
        _TASKS.pop(sid, None)


def _task_get(sid):
    with _TASK_MU:
        t = _TASKS.get(sid)
        return dict(t) if t else None


def _queue_position(sid):
    """排队位置：在我之前还有几个 queued。"""
    with _TASK_MU:
        n = 0
        for k, v in _TASKS.items():
            if v.get("status") == "queued" and v.get("queued_at", 0) < _TASKS.get(sid, {}).get("queued_at", 0):
                n += 1
        return n + 1


def tasks_snapshot():
    now = time.time()
    with _TASK_MU:
        items = []
        for sid, t in _TASKS.items():
            items.append({"id": sid, "status": t["status"], "model": t.get("model"),
                          "title": (t.get("title") or "")[:40],
                          "elapsed": round(now - t["started"], 1),
                          "round": t.get("round", 0)})
    return {"ok": True, "running": [x for x in items if x["status"] == "running"],
            "queued": [x for x in items if x["status"] == "queued"],
            "max_parallel": MAX_PARALLEL}


def task_stop_all():
    with _TASK_MU:
        sids = list(_TASKS.keys())
        for t in _TASKS.values():
            t["stop"].set()
    _STOP.set()
    return {"ok": True, "stopped": sids}



def web_dir():
    global WEB_DIR
    if WEB_DIR and os.path.isdir(WEB_DIR):
        return WEB_DIR
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (os.path.join(here, "..", "web"),
                 os.path.join(getattr(sys, "_MEIPASS", here), "web")):
        cand = os.path.abspath(cand)
        if os.path.isdir(cand):
            WEB_DIR = cand
            return cand
    return os.path.abspath(os.path.join(here, "..", "web"))


# --------------------------------------------------------------------------
# 配置 / 会话
# --------------------------------------------------------------------------
def _read(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


DEFAULT_CONFIG = {
    "base": "",
    "route_label": "",
    "model": "qwen3-coder:30b",
    "temperature": 0.6,
    "max_steps": 8,
    "agent": True,
    "show_think": True,
    "cwd": os.path.expanduser("~"),
    "system_note": "",
    "sizes": {},
    "win": {"w": 1320, "h": 800},
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(_read(CONFIG_PATH, {}) or {})
    if not cfg.get("cwd") or not os.path.isdir(cfg.get("cwd")):
        cfg["cwd"] = os.path.expanduser("~")
    return cfg


def save_config(cfg):
    _write(CONFIG_PATH, cfg)


def mask(tok):
    return (tok[:12] + "…") if tok else "(无需)"


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "R1Studio/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):  # 静音
        pass

    # ---------------- 基础 ----------------
    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not n:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8", "ignore"))
        except Exception:
            return {}

    def _static(self, rel):
        root = web_dir()
        p = os.path.abspath(os.path.join(root, rel.lstrip("/")))
        if not p.startswith(os.path.abspath(root)):
            return self._send(403, {"error": "forbidden"})
        if not os.path.isfile(p):
            p = os.path.join(root, "index.html")
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
        }.get(os.path.splitext(p)[1].lower(), "application/octet-stream")
        with open(p, "rb") as f:
            data = f.read()
        self._send(200, data, ctype)

    def do_GET(self):
        path = self.path.split("?")[0]
        try:
            if path in ("/", "/index.html"):
                return self._static("index.html")
            if path.startswith(("/app.", "/favicon", "/logo", "/v")):
                return self._static(path)
            if path == "/api/state":
                return self._send(200, self._state())
            if path == "/api/fs":
                q = self._query()
                return self._send(200, self._fs_list(q.get("path") or ""))
            if path == "/api/file":
                q = self._query()
                return self._send(200, self._fs_read(q.get("path") or ""))
            if path == "/api/sessions":
                return self._send(200, {"sessions": _read(SESS_PATH, []) or []})
            if path == "/api/health":
                return self._send(200, {"ok": True, "version": VERSION})
            if path == "/api/tasks":
                return self._send(200, tasks_snapshot())
            return self._send(404, {"error": "not found"})
        except Exception:
            return self._send(500, {"error": traceback.format_exc()[-800:]})

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            if path == "/api/chat":
                return self._chat(self._json_body())
            if path == "/api/stop":
                # 只停目标会话；不传 id 时停全部（兼容旧调用）
                b = self._json_body()
                sid = (b.get("id") or "").strip()
                if sid:
                    t = _task_get(sid)
                    if t:
                        t["stop"].set()
                        return self._send(200, {"ok": True, "stopped": sid})
                    return self._send(200, {"ok": True, "stopped": None,
                                            "note": "该会话没有正在执行的任务"})
                return self._send(200, task_stop_all())
            if path == "/api/tasks":
                return self._send(200, tasks_snapshot())
            if path == "/api/config":
                return self._send(200, self._save_cfg(self._json_body()))
            if path == "/api/sessions":
                body = self._json_body()
                _write(SESS_PATH, body.get("sessions") or [])
                return self._send(200, {"ok": True})
            if path == "/api/route/refresh":
                return self._send(200, self._route(force=True))
            if path == "/api/selftest":
                return self._send(200, self._selftest())
            if path == "/api/models":
                return self._send(200, self._models())
            return self._send(404, {"error": "not found"})
        except Exception:
            return self._send(500, {"error": traceback.format_exc()[-800:]})

    def _query(self):
        from urllib.parse import parse_qs, unquote, urlparse
        q = parse_qs(urlparse(self.path).query)
        return {k: unquote(v[0]) for k, v in q.items()}

    # ---------------- 业务 ----------------
    def _route(self, force=False, vision=False):
        cfg = load_config()
        cur = cfg.get("base") or ""
        # 已保存的链路先快速探一次，通了就不必全扫。
        # 视觉请求不复用保存的 base —— 那多半是生产机，不能压它。
        if cur and not force and not vision:
            tok = None if "11434" in cur else llm.GW_TOKEN
            ok, ms = llm.probe(cur, tok, 1.5)
            if ok:
                return {"base": cur, "token": tok, "label": cfg.get("route_label") or "已保存",
                        "ms": ms, "candidates": []}
        r = llm.auto_route(force=force, saved=cur, vision=vision)
        # ⛔ 视觉请求的落点不能写回 cfg["base"]：
        # 一旦写回，下一句纯文本就会去空闲机 spark4（Tailscale 中继 390ms +
        # 模型冷加载），实测要 65 秒 —— 看起来就是「卡住」。
        # cfg["base"] 只记录文本通道的落点。
        if r.get("base") and not vision:
            cfg["base"] = r["base"]
            cfg["route_label"] = r.get("label") or ""
            save_config(cfg)
        return r

    def _models(self):
        cfg = load_config()
        route = self._route()
        base = route.get("base") or cfg.get("base")
        if not base:
            return {"ok": False, "models": [], "error": "没有可用链路"}
        try:
            ms = llm.list_models(base, route.get("token"))
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "models": [], "error": "%s: %s" % (type(e).__name__, str(e)[:200])}
        out = []
        for m in ms:
            nm = m.get("name") or ""
            out.append({"name": nm,
                        "size": m.get("size") or 0,
                        "tags": llm.caps_of(nm),
                        "reasoner": llm.is_reasoner(nm)})
        out.sort(key=lambda x: (-x["size"]))
        return {"ok": True, "models": out, "base": base,
                "route_label": route.get("label"), "ms": route.get("ms")}

    def _state(self):
        cfg = load_config()
        route = self._route()
        models = self._models() if route.get("base") else {"models": []}
        return {
            "ok": True,
            "version": VERSION,
            "config": cfg,
            "route": {"base": route.get("base"), "label": route.get("label"),
                      "ms": route.get("ms"), "token": mask(route.get("token")),
                      "candidates": [{"label": c["label"], "base": c["base"],
                                      "ok": c["ok"], "ms": c["ms"]}
                                     for c in (route.get("candidates") or [])]},
            "models": models.get("models") or [],
            "host": socket.gethostname(),
            "data_dir": DATA_DIR,
        }

    def _save_cfg(self, body):
        cfg = load_config()
        for k in ("base", "model", "temperature", "max_steps", "agent",
                  "show_think", "cwd", "system_note", "route_label"):
            if k in body:
                cfg[k] = body[k]
        try:
            cfg["temperature"] = float(cfg.get("temperature") or 0.6)
            cfg["max_steps"] = int(cfg.get("max_steps") or 8)
        except Exception:
            cfg["temperature"], cfg["max_steps"] = 0.6, 8
        save_config(cfg)
        return {"ok": True, "config": cfg}

    def _fs_list(self, path):
        path = path or load_config().get("cwd") or os.path.expanduser("~")
        p = os.path.abspath(os.path.expanduser(path))
        if os.path.isfile(p):
            p = os.path.dirname(p)
        if not os.path.isdir(p):
            return {"ok": False, "error": "目录不存在", "path": p}
        items = []
        try:
            with os.scandir(p) as it:
                for e in it:
                    try:
                        isdir = e.is_dir()
                        size = 0 if isdir else e.stat().st_size
                    except Exception:
                        isdir, size = False, 0
                    items.append({"name": e.name, "dir": isdir, "size": size})
        except PermissionError:
            return {"ok": False, "error": "无权限", "path": p}
        items.sort(key=lambda x: (not x["dir"], x["name"].lower()))
        parent = os.path.dirname(p)
        return {"ok": True, "path": p, "parent": parent if parent != p else None,
                "items": items[:500]}

    def _fs_read(self, path):
        p = os.path.abspath(os.path.expanduser(path or ""))
        if not os.path.isfile(p):
            return {"ok": False, "error": "文件不存在"}
        if os.path.getsize(p) > 3 * 1024 * 1024:
            return {"ok": False, "error": "文件超过 3MB，请在对话里让 Agent 分段读"}
        raw = open(p, "rb").read()
        for enc in ("utf-8-sig", "utf-8", "gbk"):
            try:
                return {"ok": True, "path": p, "name": os.path.basename(p),
                        "text": raw.decode(enc)}
            except Exception:
                continue
        return {"ok": False, "error": "二进制或未知编码文件"}

    def _selftest(self):
        return do_selftest()

    # ---------------- 流式对话（按会话并发） ----------------
    def _chat(self, body):
        sid = (body.get("id") or "").strip() or ("__anon_%d" % threading.get_ident())
        task = _task_register(sid, body.get("model"), body.get("title") or "")
        if task is None:
            # 同一会话不允许两条流并发：内容会串，且停止语义会打架。
            # 不同会话完全可以同时跑，这是本次重构的核心。
            return self._send(409, {"error": "这个会话正在执行，切到别的会话可以同时跑，或先停止它"})
        stop_ev = task["stop"]
        got_slot = False
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            # SSE 没有 Content-Length，若用 keep-alive 客户端永远等不到 EOF，
            # 表现为「模型答完了但页面一直转圈」/ 脚本读流卡死。必须显式关闭连接。
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.close_connection = True

            def emit(d):
                try:
                    self.wfile.write(("data: " + json.dumps(d, ensure_ascii=False) + "\n\n")
                                     .encode("utf-8"))
                    self.wfile.flush()
                except Exception:
                    stop_ev.set()

            # ---- 抢并发槽：满了就排队，可随时取消，绝不 429 硬拒 ----
            pos = _queue_position(sid)
            if pos > 1:
                emit({"type": "queued", "pos": pos - 1,
                      "message": "前面还有 %d 个任务，排队中…" % (pos - 1)})
            while True:
                if stop_ev.is_set():
                    emit({"type": "end", "answer": "", "steps": [], "ms": 0, "canceled": True})
                    return
                if _SLOTS.acquire(timeout=0.35):
                    got_slot = True
                    break
            _task_set_status(sid, "running")
            if pos > 1:
                emit({"type": "status", "text": "轮到你了，开始执行…"})

            cfg = load_config()
            # 先解析请求，才知道该走「视觉池」还是「文本池」
            model = body.get("model") or cfg["model"]
            temperature = float(body.get("temperature") or cfg["temperature"])
            max_steps = int(body.get("max_steps") or cfg["max_steps"])
            cwd = body.get("cwd") or cfg["cwd"]
            history = body.get("messages") or []
            images = body.get("images") or None
            if images:
                images = [im.split(",", 1)[-1] for im in images]
            direct = not bool(body.get("agent", cfg.get("agent", True)))
            # 带图 / 模型名含 vl / 模型不在本机文本池里 → 走视觉池（空闲新机）
            vision = bool(images) or ("vl" in (model or "").lower())
            route = self._route(vision=vision)
            # 硬探一次：saved base 可能"看起来有"但实际已断（Tailscale 掉线 / 关机 /
            # 网关 token 过期），1.5s 的软探很容易放过它，随后请求就抛 10061。
            if route.get("base"):
                ok, _ms = llm.probe(route["base"], route.get("token"), 3.0)
                if not ok:
                    emit({"type": "notice",
                          "message": "当前线路 %s 无响应，正在切换备用线路…" % route.get("label")})
                    route = self._route(force=True, vision=vision)
            if not route.get("base"):
                emit({"type": "error", "message": "没有可用链路：DGX 与 PC 都探不通。请检查网络或 VPN。"})
                emit({"type": "end", "answer": "", "steps": [], "ms": 0})
                return

            # 视觉模型若不在所选节点上，换成本节点实际有的 VL 模型
            if vision and route.get("base"):
                try:
                    have = [m.get("name") or m.get("model")
                            for m in (llm.list_models(route["base"], route.get("token")) or [])]
                except Exception:
                    have = []
                if have and model not in have:
                    vl = [n for n in have if "vl" in (n or "").lower()]
                    if vl:
                        # 优先 MoE 型号：30b-a3b 实测 10–12s，稠密 32b 要 53s
                        vl.sort(key=lambda n: (0 if "a3b" in n.lower() else 1))
                        emit({"type": "notice",
                              "message": "该节点无 %s，已改用 %s" % (model, vl[0])})
                        model = vl[0]

            # 远程（Tailscale / 公网）场景下 DGX 上的大模型多半是冷的：
            # 19.6GB 的 VLM 从磁盘进显存要 10–60s，这段时间模型一个字节都不吐，
            # 界面若不解释就会被当成「卡死」。这里先给提示 + 后台预热，双管齐下。
            _vision = bool(images) or ("vl" in (model or "").lower())
            emit({"type": "status",
                  "text": ("正在唤醒视觉模型 %s（首次加载需 10–60 秒，请勿重复发送）…" % model)
                          if _vision else ("正在连接 %s…" % model)})
            if route.get("base"):
                llm.warmup_async(route["base"], route.get("token"), model)

            # 断链自动换线重试：10061(拒绝连接) / 超时 / URLError 是"链路死了"而不是
            # "问题问错了"，换一条线路重来一次，避免把底层网络异常直接甩给用户看。
            _CONN_SIGNS = ("10061", "10060", "10054", "Connection refused",
                           "ConnectionReset", "URLError", "timed out", "TimeoutError",
                           "No route to host", "Name or service not known")
            last_err = None
            for _attempt in (1, 2):
                try:
                    agent.run(route, model, history, emit,
                              stop_flag=stop_ev, max_steps=max_steps, cwd=cwd,
                              temperature=temperature, images=images, direct=direct,
                              note=cfg.get("system_note") or "")
                    last_err = None
                    break
                except Exception as e:  # noqa: BLE001
                    last_err = e
                    msg = "%s: %s" % (type(e).__name__, str(e))
                    if _attempt == 1 and any(s in msg for s in _CONN_SIGNS):
                        emit({"type": "notice",
                              "message": "链路中断（%s），已切到备用线路重试…" % route.get("label")})
                        route = self._route(force=True)
                        if route.get("base"):
                            continue
                    break
            if last_err is not None:
                raise last_err
        except Exception:
            try:
                self.wfile.write(("data: " + json.dumps(
                    {"type": "error", "message": traceback.format_exc()[-500:]},
                    ensure_ascii=False) + "\n\n").encode("utf-8"))
            except Exception:
                pass
        finally:
            if got_slot:
                try:
                    _SLOTS.release()
                except Exception:
                    pass
            _task_unregister(sid)


def seed_sessions():
    """首次运行时把内置示例会话放进用户数据目录。

    目的：装完第一次打开就有东西可看，用户立刻能明白
    「已思考 / 执行轨迹 / 步骤卡」长什么样，而不是面对一个空白页。
    只在 sessions.json 不存在时写一次，永不覆盖用户自己的会话。
    """
    try:
        if os.path.exists(SESS_PATH):
            return
        src = os.path.join(web_dir(), "seed_sessions.json")
        if not os.path.isfile(src):
            return
        with open(src, "r", encoding="utf-8") as f:
            data = json.load(f)
        os.makedirs(DATA_DIR, exist_ok=True)
        _write(SESS_PATH, data)
    except Exception:
        pass


def serve(port=0, host="127.0.0.1"):
    """起 HTTP 服务。

    port=0 时不再交给系统随机分配，而是在 18600-18699 里挑一个空口。
    原因：Windows 临时端口段（49152+）会被 WebView2 的连接反复占用，
    实测出现过"窗口能打开、几秒后监听消失"的情况，固定段位可以规避。
    """
    seed_sessions()
    if port:
        httpd = ThreadingHTTPServer((host, port), Handler)
    else:
        last = None
        httpd = None
        for p in range(18600, 18700):
            try:
                httpd = ThreadingHTTPServer((host, p), Handler)
                break
            except OSError as e:
                last = e
                continue
        if httpd is None:
            raise last or OSError("18600-18699 全部被占用")
    httpd.daemon_threads = True
    return httpd, httpd.server_address[1]


def do_selftest():
    """链路 + 模型 + 工具三项自检。CLI（--selftest）与界面共用。"""
    from . import tools as _tools
    out = []
    cfg = load_config()
    t0 = time.time()

    r = llm.auto_route(force=True)
    out.append({"k": "链路探测", "ok": bool(r.get("base")),
                "v": "%s %s (%sms)" % (r.get("label") or "-",
                                       r.get("base") or "-", r.get("ms"))})
    for c in (r.get("candidates") or []):
        out.append({"k": "  ↳ " + c["label"], "ok": c["ok"], "v": "%sms" % c["ms"]})
    if not r.get("base"):
        out.append({"k": "总耗时", "ok": False, "v": "%.1fs · 无可用链路" % (time.time() - t0)})
        return {"ok": False, "items": out}

    cfg["base"], cfg["route_label"] = r["base"], r.get("label") or ""
    save_config(cfg)

    try:
        ms = llm.list_models(r["base"], r.get("token"))
        out.append({"k": "模型列表", "ok": bool(ms), "v": "%d 个 · %s" % (
            len(ms), ", ".join(sorted((m.get("name") or "") for m in ms)[:4]))})
    except Exception as e:  # noqa: BLE001
        out.append({"k": "模型列表", "ok": False, "v": str(e)[:120]})

    try:
        t1 = time.time()
        txt = llm.chat_once(r["base"], r.get("token"), cfg["model"],
                            [{"role": "user", "content": "只回复两个字：通了"}],
                            temperature=0.1, num_predict=24, timeout=180)
        out.append({"k": "真实推理 · %s" % cfg["model"], "ok": "通" in (txt or ""),
                    "v": "%.1fs · %s" % (time.time() - t1, (txt or "").strip()[:40])})
    except Exception as e:  # noqa: BLE001
        out.append({"k": "真实推理", "ok": False, "v": str(e)[:140]})

    try:
        rr = _tools.call("list_dir", {"path": cfg["cwd"]})
        out.append({"k": "本地工具 list_dir", "ok": bool(rr.get("ok")),
                    "v": (rr.get("summary") or "")[:70]})
    except Exception as e:  # noqa: BLE001
        out.append({"k": "本地工具", "ok": False, "v": str(e)[:120]})

    try:
        rr = _tools.call("run_python", {"code": "print(6*7)"})
        out.append({"k": "本地工具 run_python", "ok": bool(rr.get("ok")) and "42" in (rr.get("output") or ""),
                    "v": "6*7 = " + ("42" if "42" in (rr.get("output") or "") else "?!")})
    except Exception as e:  # noqa: BLE001
        out.append({"k": "本地工具 run_python", "ok": False, "v": str(e)[:120]})

    out.append({"k": "总耗时", "ok": True, "v": "%.1fs" % (time.time() - t0)})
    return {"ok": all(x["ok"] for x in out if not x["k"].startswith("  ↳")),
            "items": out}


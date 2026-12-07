# -*- coding: utf-8 -*-
"""大模型客户端 + 多链路自动选路。

链路现状（2026-11-07 实测）：
  LAN 网关 192.168.1.78:18940   200 / 24ms   ← 通常最快
  直连 Ollama 192.168.1.78:11434 200 / 20ms
  Tailscale 100.97.27.19:18940  DNS/路由常失效
  公网 Funnel *.ts.net           本机 DNS 解析会卡 8~11s（上一版"起不了模型"的根因）
所以必须先并行探测，再选最快的可用链路，不能写死。
"""
import json
import os
import threading
import time
import urllib.error
import urllib.request

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------
GW_TOKEN = "sk-dgx-b9497ba33fdc8b8425b33b995bcb2548ee35a11e"
OLD_TOKEN = "dgx-21bd2741aa423a56745df13ee398894b72c9"

PUB = "https://spark-a8d2.tail83f79e.ts.net/dgx"

# ---- 两台 DGX 的分工（2026-12-08 实测定案）----
# spark-a8d2 (dgx)  = 生产机，同网段 1ms，跑着 26 个容器，只让它干文本活
# spark-d69d (dgx2) = 新机，Tailscale 经 sfo 中继 ~390ms，GPU 1% / 104GB 空闲，
#                     有 qwen3-vl:32b / qwen3-vl:30b-a3b / qwen2.5vl / llava / minicpm-v
# VLM 一律压到空闲的新机，不去挤生产机的显存。
DGX2_TS = "http://spark4.tail83f79e.ts.net:11434"
DGX2_IP = "http://100.81.101.18:11434"

# 顺序即优先级（同一池内按列表先后取第一个探测通过的）。
ROUTES_TEXT = [
    ("dgx", "直连 Ollama", "http://192.168.1.78:11434", False),
    ("dgx", "Tailscale 直连", "http://spark-a8d2.tail83f79e.ts.net:11434", False),
    ("dgx", "Tailscale IP", "http://100.97.27.19:11434", False),
    ("dgx2", "新DGX 直连", DGX2_TS, False),
    ("dgx2", "新DGX IP", DGX2_IP, False),
    ("dgx", "内网网关", "http://192.168.1.78:18940/node/dgx", True),
    ("dgx", "Tailscale 网关", "http://100.97.27.19:18940/node/dgx", True),
    ("dgx", "公网 Funnel", PUB + "/node/dgx", True),
    ("dgx", "公网机房", "https://robotics-ev-atlas.app.workbuddy.host", False),
]

ROUTES_VISION = [
    ("dgx2", "新DGX 直连（空闲机）", DGX2_TS, False),
    ("dgx2", "新DGX IP（空闲机）", DGX2_IP, False),
    ("dgx", "直连 Ollama", "http://192.168.1.78:11434", False),
    ("dgx", "Tailscale 直连", "http://spark-a8d2.tail83f79e.ts.net:11434", False),
    ("dgx", "Tailscale IP", "http://100.97.27.19:11434", False),
]

ROUTES = ROUTES_TEXT           # 向后兼容

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_UA = {"User-Agent": "dgx-r1-studio/1.0", "Accept": "application/json"}

# 模型驻留时长。DGX 是生产机，VLM 有 19.6GB，不能常驻吃显存；
# 给 10 分钟：一轮对话里连续几步不用重新加载，闲置即自动卸载，不挤占生产推理。
KEEP_ALIVE = "10m"


def opener():
    return _OPENER


def headers(token=None, extra=None):
    h = dict(_UA)
    if token:
        h["Authorization"] = "Bearer " + token
    if extra:
        h.update(extra)
    return h


# --------------------------------------------------------------------------
# 链路探测
# --------------------------------------------------------------------------
def probe(base, token, timeout=2.5):
    """GET {base}/api/tags，返回 (ok, ms)。不做异常外抛。"""
    t0 = time.time()
    try:
        req = urllib.request.Request(base.rstrip("/") + "/api/tags",
                                     headers=headers(token))
        with _OPENER.open(req, timeout=timeout) as r:
            r.read(64)
            ok = 200 <= r.status < 300
        return ok, int((time.time() - t0) * 1000)
    except Exception:
        return False, int((time.time() - t0) * 1000)


def auto_route(force=False, saved=None, vision=False):
    """并行探所有链路，返回 {base, token, label, ms, node, candidates}。

    vision=True 时用「视觉池」：优先空闲的新 DGX，避免把 20GB 的 VLM
    压到跑着 26 个容器的生产机上。
    选路按池内列表顺序（即人工设定的优先级），而不是按延迟排序 ——
    延迟最低的往往正是那台不该被压的生产机。
    """
    pool = ROUTES_VISION if vision else ROUTES_TEXT
    out = {"base": None, "token": None, "label": None, "ms": None, "node": None,
           "candidates": [], "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    lock = threading.Lock()
    results = []

    def work(idx_item):
        idx, item = idx_item
        nid, label, base, needtok = item
        tok = GW_TOKEN if needtok else None
        # 局域网直连不需要 token；网关必须带
        ok, ms = probe(base, tok, 2.5)
        with lock:
            results.append({"id": nid, "label": label, "base": base,
                            "token": tok, "ok": ok, "ms": ms, "pri": idx})

    ths = [threading.Thread(target=work, args=((i, it),), daemon=True)
           for i, it in enumerate(pool)]
    for t in ths:
        t.start()
    for t in ths:
        t.join(timeout=6)

    results.sort(key=lambda x: (not x["ok"], x["pri"]))
    out["candidates"] = results

    pool_bases = {r["base"].rstrip("/") for r in results}
    pick = None
    # 视觉请求绝不复用 saved：saved 通常是 1ms 的生产机，它在视觉池里排在后面，
    # 但「复用」会把它直接提回第一顺位，等于绕过了防压生产的排序。
    if saved and not vision and saved.rstrip("/") in pool_bases:
        for r in results:
            if r["ok"] and r["base"].rstrip("/") == saved.rstrip("/"):
                pick = r
                break
    if pick is None:
        pick = next((r for r in results if r["ok"]), None)

    if pick:
        out.update(base=pick["base"], token=pick["token"], node=pick["id"],
                   label=pick["label"], ms=pick["ms"])
    return out


# --------------------------------------------------------------------------
# 模型
# --------------------------------------------------------------------------
def list_models(base, token, timeout=8):
    req = urllib.request.Request(base.rstrip("/") + "/api/tags",
                                 headers=headers(token))
    with _OPENER.open(req, timeout=timeout) as r:
        d = json.loads(r.read().decode("utf-8", "ignore"))
    return d.get("models") or []


def caps_of(name):
    n = (name or "").lower()
    tags = []
    if "vl" in n or "vision" in n or "llava" in n or "minicpm-v" in n:
        tags.append("视觉")
    if "r1" in n or "think" in n or "qwq" in n or "reason" in n:
        tags.append("推理")
    if "coder" in n or "code" in n:
        tags.append("代码")
    return tags


def is_reasoner(name):
    n = (name or "").lower()
    return any(k in n for k in ("r1", "qwq", "reason", "think"))


# --------------------------------------------------------------------------
# 流式对话（Ollama 原生 /api/chat，NDJSON）
# --------------------------------------------------------------------------
def chat_stream(base, token, model, messages, temperature=0.6,
                num_predict=4096, on_think=None, on_delta=None,
                stop_flag=None, timeout=600, images=None, tools=None):
    """流式生成。返回 (正文, 思维链, 原生工具调用列表)。

    images：base64 字符串列表（仅视觉模型），会附加到最后一条 user 消息。
    tools：Ollama 原生工具 schema 列表；模型支持时会返回 message.tool_calls。
    """
    url = base.rstrip("/") + "/api/chat"
    msgs = [dict(m) for m in messages]
    if images:
        if msgs and msgs[-1].get("role") == "user":
            msgs[-1]["images"] = list(images)
        else:
            msgs.append({"role": "user", "content": "", "images": list(images)})

    payload = {
        "model": model,
        "messages": msgs,
        "stream": True,
        "keep_alive": KEEP_ALIVE,
        "options": {"temperature": temperature, "num_predict": int(num_predict)},
    }
    if tools:
        payload["tools"] = tools

    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers(token, {"Content-Type": "application/json"}))
    out, think, calls = [], [], []
    # ---- 看门狗 ----
    # urllib 的 timeout 只管单次 recv，`for raw in r` 在链路中途静默时仍会一直等，
    # 最长可等到 600s，界面上就是「卡住不动」。这里改成：
    #   首字节最多等 FIRST_STALL（冷启动加载 19.6GB VLM 实测 11–60s，给足）
    #   出字之后两包之间最多等 MID_STALL，超了立刻抛错让上层换线路重试
    FIRST_STALL = 180
    MID_STALL = 75
    deadline = time.time() + float(timeout)
    got_any = False
    with _OPENER.open(req, timeout=FIRST_STALL) as r:
        sock = None
        try:
            sock = r.fp.raw._sock          # CPython http.client 内部，拿不到就算了
        except Exception:
            sock = None
        while True:
            if stop_flag is not None and stop_flag.is_set():
                break
            if time.time() > deadline:
                raise TimeoutError("整体超时 %.0fs，已中止" % float(timeout))
            try:
                raw = r.readline()
            except Exception as e:  # noqa: BLE001
                name = type(e).__name__
                if "timeout" in name.lower() or "timed out" in str(e).lower():
                    if not got_any:
                        raise RuntimeError(
                            "首字节超时：%ds 内模型没有任何输出（可能正在加载大模型或链路已断）"
                            % FIRST_STALL)
                    raise RuntimeError("流中断：%ds 没有新数据（链路静默，已中止）" % MID_STALL)
                raise
            if not raw:
                break
            if not got_any:
                got_any = True
                if sock is not None:
                    try:
                        sock.settimeout(MID_STALL)   # 出字后收紧，快速发现断流
                    except Exception:
                        pass
            line = raw.decode("utf-8", "ignore").strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("error"):
                raise RuntimeError(str(obj["error"])[:300])
            msg = obj.get("message") or {}
            th = msg.get("thinking")
            ct = msg.get("content")
            tcs = msg.get("tool_calls")
            if th:
                think.append(th)
                if on_think:
                    on_think(th)
            if ct:
                out.append(ct)
                if on_delta:
                    on_delta(ct)
            if tcs:
                calls.extend(tcs)
            if obj.get("done"):
                break
    return "".join(out), "".join(think), calls


def chat_once(base, token, model, messages, temperature=0.3, num_predict=2048,
              timeout=600, images=None):
    txt, _, _ = chat_stream(base, token, model, messages, temperature=temperature,
                            num_predict=num_predict, timeout=timeout, images=images)
    return txt


def warmup_async(base, token, model):
    """后台把模型先加载进显存，不等待结果。

    作用：用户点发送时模型已在加载，界面能立刻显示「正在唤醒模型」，
    而不是傻等 30–60 秒以为卡死。失败完全静默（下一句 chat 会自己加载）。
    """
    def _run():
        try:
            payload = {"model": model, "prompt": "", "stream": False,
                       "keep_alive": KEEP_ALIVE, "options": {"num_predict": 1}}
            req = urllib.request.Request(
                base.rstrip("/") + "/api/generate",
                data=json.dumps(payload).encode("utf-8"),
                headers=headers(token, {"Content-Type": "application/json"}))
            with _OPENER.open(req, timeout=240) as r:
                r.read(128)
        except Exception:
            pass

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t

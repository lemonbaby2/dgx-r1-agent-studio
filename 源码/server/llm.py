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

# (节点 id, 链路标签, base, 是否带 token)
# 顺序即优先级：局域网直连最快最稳，排第一；Tailscale/公网易断，靠后。
ROUTES = [
    ("dgx", "直连 Ollama", "http://192.168.1.78:11434", False),
    ("dgx", "内网网关", "http://192.168.1.78:18940/node/dgx", True),
    ("dgx", "Tailscale 网关", "http://100.97.27.19:18940/node/dgx", True),
    ("dgx", "公网 Funnel", PUB + "/node/dgx", True),
    ("dgx", "公网机房", "https://robotics-ev-atlas.app.workbuddy.host", False),
]

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_UA = {"User-Agent": "dgx-r1-studio/1.0", "Accept": "application/json"}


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


def auto_route(force=False, saved=None):
    """并行探所有链路，返回 {base, token, label, ms, candidates}。

    saved：上次选中的 base，命中且探测通过时优先复用（省 1 次探测）。
    """
    out = {"base": None, "token": None, "label": None, "ms": None,
           "candidates": [], "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    lock = threading.Lock()
    results = []

    def work(item):
        nid, label, base, needtok = item
        tok = GW_TOKEN if needtok else None
        # 局域网直连不需要 token；网关必须带
        ok, ms = probe(base, tok, 2.5)
        with lock:
            results.append({"id": nid, "label": label, "base": base,
                            "token": tok, "ok": ok, "ms": ms})

    ths = [threading.Thread(target=work, args=(it,), daemon=True) for it in ROUTES]
    for t in ths:
        t.start()
    for t in ths:
        t.join(timeout=6)

    results.sort(key=lambda x: (not x["ok"], x["ms"] if x["ok"] else 0))
    out["candidates"] = results

    pick = None
    if saved:
        for r in results:
            if r["ok"] and r["base"].rstrip("/") == saved.rstrip("/"):
                pick = r
                break
    if pick is None:
        pick = next((r for r in results if r["ok"]), None)

    if pick:
        out.update(base=pick["base"], token=pick["token"],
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
        "options": {"temperature": temperature, "num_predict": int(num_predict)},
    }
    if tools:
        payload["tools"] = tools

    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers(token, {"Content-Type": "application/json"}))
    out, think, calls = [], [], []
    with _OPENER.open(req, timeout=timeout) as r:
        for raw in r:
            if stop_flag is not None and stop_flag.is_set():
                break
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

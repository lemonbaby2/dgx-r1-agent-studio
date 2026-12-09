"""R1 Studio × Tailscale × VLM 端到端实测。

A. 本机（LAN 优先）发图 → 全链路（选路 / 预热 / VLM 流式）
B. 屏蔽 LAN 线路 → 证明自动落到 Tailscale 并真能答
C. /api/route/refresh 回来的实际线路
"""
import base64
import json
import os
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "源码"))
from server import app as r1app      # noqa: E402
import server.llm as L               # noqa: E402

IMG = os.path.join(HERE, r"_vlm\probe.png")
PORT = 18751
OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post_chat(body, timeout=300):
    req = urllib.request.Request(
        "http://127.0.0.1:%d/api/chat" % PORT,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    evs, t0 = [], time.time()
    with OP.open(req, timeout=timeout) as r:
        for line in r:
            line = line.decode("utf-8", "ignore").strip()
            if line.startswith("data: "):
                evs.append((time.time() - t0, json.loads(line[6:])))
    return evs


def kinds(evs):
    d = {}
    for _t, e in evs:
        d[e.get("type")] = d.get(e.get("type"), 0) + 1
    return d


def answer_of(evs):
    s = "".join(e.get("text", "") for _t, e in evs if e.get("type") == "delta")
    if s.strip():
        return s
    return next((e.get("answer", "") for _t, e in evs if e.get("type") == "end"), "") or ""


def show(evs):
    for t, e in evs:
        if e.get("type") in ("notice", "status", "error"):
            print("  [%5.1fs] %-7s %s" % (t, e["type"], (e.get("text") or e.get("message") or "")[:90]))


def main():
    httpd, port = r1app.serve(PORT)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    time.sleep(1.2)
    print("服务已起 :%d" % port)

    b64 = base64.b64encode(open(IMG, "rb").read()).decode()

    # ---------------- A ----------------
    print("\n========== A. 本机 LAN 优先 + 视觉 ==========")
    t0 = time.time()
    evs = post_chat({"id": "e2e-a", "model": "qwen3-vl:30b-a3b-instruct",
                     "messages": [{"role": "user",
                                   "content": "图里几个图形？分别什么形状什么颜色？只讲看到的。"}],
                     "agent": False, "max_steps": 1, "images": [b64]})
    print("事件:", kinds(evs), " 墙钟 %.1fs" % (time.time() - t0))
    show(evs)
    ans = answer_of(evs)
    print("  回答:", ans[:280].replace("\n", " ") or "(空)")
    a_ok = any(k in ans for k in ("矩形", "方形", "圆", "正方形", "circle", "square"))

    # ---------------- B ----------------
    print("\n========== B. 屏蔽 LAN → 应自动落到 Tailscale ==========")
    old = list(L.ROUTES_TEXT)
    for i, r in enumerate(old):
        if "192.168.1.78" in r[2]:
            L.ROUTES[i] = (r[0], r[1], "http://127.0.0.1:9", r[3])
    t0 = time.time()
    picked = L.auto_route(force=True, saved=None)
    cost = time.time() - t0
    print("  选路耗时 %.1fs → base=%s label=%s" % (cost, picked.get("base"), picked.get("label")))
    b_ok = ("ts.net" in (picked.get("base") or "")) or ("100.97" in (picked.get("base") or ""))
    if b_ok:
        txt = L.chat_once(picked["base"], picked.get("token"), "qwen3-coder:30b",
                          [{"role": "user", "content": "只回两个字：在线"}],
                          num_predict=16, timeout=180)
        print("  经 Tailscale 实际回答:", (txt or "(空)")[:120].replace("\n", " "))
        b_ok = bool(txt.strip())
    L.ROUTES_TEXT[:] = old

    # ---------------- C ----------------
    print("\n========== C. 服务端 /api/route/refresh ==========")
    _rq = urllib.request.Request("http://127.0.0.1:%d/api/route/refresh" % PORT, data=b"{}", headers={"Content-Type": "application/json"})
    with OP.open(_rq, timeout=40) as r:
        d = json.loads(r.read().decode())
    print("  base =", d.get("base"), "| label =", d.get("label"), "| ms =", d.get("ms"))
    print("  候选:", [(c.get("label"), c.get("ok")) for c in d.get("candidates") or []])
    c_ok = bool(d.get("base"))

    print("\n================ 判定 ================")
    print("A 视觉看图(本机)      :", "PASS" if a_ok else "FAIL")
    print("B 断 LAN 自动换 Tailscale:", "PASS" if b_ok else "FAIL")
    print("C 线路接口正常        :", "PASS" if c_ok else "FAIL")
    print("总结:", "ALL PASS" if (a_ok and b_ok and c_ok) else "有失败项")


if __name__ == "__main__":
    main()

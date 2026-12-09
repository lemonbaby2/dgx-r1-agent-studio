"""VLM 视觉链路实测：经 Tailscale 调 DGX 上的 qwen3-vl。"""
import base64, json, sys, time, urllib.request

HOST = "http://100.97.27.19:11434"
MODEL = "qwen3-vl:30b-a3b-instruct"
IMG = r"E:/实时宁波sop/10_工程与发布/DGX-R1-Agent-Studio-20261107/_vlm/probe.png"


def post(path, payload, timeout=180):
    req = urllib.request.Request(
        HOST + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def get(path, timeout=30):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(HOST + path, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


t0 = time.time()
tags = get("/api/tags")
names = [m["name"] for m in tags["models"]]
print("在线模型 %d 个，含 VLM: %s" % (len(names), MODEL in names))
if MODEL not in names:
    print("!! VLM 不在列表里，实际:", names)
    sys.exit(2)

b64 = base64.b64encode(open(IMG, "rb").read()).decode()
t1 = time.time()
r = post("/api/chat", {
    "model": MODEL,
    "messages": [{"role": "user", "content":
                  "这张图里有几个几何图形？分别是什么形状、什么颜色？只讲你看到的。",
                  "images": [b64]}],
    "stream": False,
    "options": {"temperature": 0.1, "num_predict": 160},
}, timeout=300)
dt = time.time() - t1
msg = r["message"]["content"]
print("--- 首包/整轮耗时 %.1fs ---" % dt)
print(msg[:600])
print("--- eval_count=%s ---" % r.get("eval_count"))
ok = any(k in msg for k in ("矩形", "方形", "圆", "rectangle", "circle", "square"))
print("\n[%s] VLM 看图链路 %s (总 %.1fs)" % ("PASS" if ok else "FAIL",
      "通" if ok else "不通", time.time() - t0))

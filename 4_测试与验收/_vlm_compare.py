"""对比两台 DGX 上的 VLM：出字速度 + 答案质量。"""
import base64
import json
import os
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
IMG = os.path.join(HERE, r"_vlm\probe.png")
B64 = base64.b64encode(open(IMG, "rb").read()).decode()
OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
Q = "图里几个图形？分别什么形状什么颜色？只讲看到的。"

CASES = [
    ("spark-d69d(新DGX,空闲)", "http://100.81.101.18:11434", "qwen3-vl:32b"),
    ("spark-d69d(新DGX,空闲)", "http://100.81.101.18:11434", "qwen3-vl:30b-a3b-instruct"),
    ("spark-a8d2(生产,1ms)", "http://100.97.27.19:11434", "qwen3-vl:30b-a3b-instruct"),
]

for label, base, model in CASES:
    payload = {"model": model, "stream": True, "keep_alive": "10m",
               "messages": [{"role": "user", "content": Q, "images": [B64]}],
               "options": {"temperature": 0.1, "num_predict": 200}}
    req = urllib.request.Request(base + "/api/chat",
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    first = None
    out = []
    try:
        with OP.open(req, timeout=300) as r:
            for line in r:
                line = line.decode("utf-8", "ignore").strip()
                if not line:
                    continue
                o = json.loads(line)
                c = (o.get("message") or {}).get("content")
                if c:
                    if first is None:
                        first = time.time() - t0
                    out.append(c)
                if o.get("done"):
                    break
        dt = time.time() - t0
        txt = "".join(out).replace("\n", " ")[:170]
        print("%-22s %-26s 首字 %5.1fs 总 %5.1fs | %s"
              % (label, model, first or -1, dt, txt))
    except Exception as e:
        print("%-22s %-26s 失败 %s: %s" % (label, model, type(e).__name__, str(e)[:80]))
    print()

# -*- coding: utf-8 -*-
"""R1 Agent Studio · 无窗口常驻服务

与 main.py 的区别：不创建 pywebview 窗口，只起 HTTP 服务 + 主线程常驻。
窗口关掉 / 远程会话断开都不会影响服务，浏览器访问 http://127.0.0.1:18600/ 即可。

用法：
    pythonw serve_headless.py            # 无黑窗，固定 18600
    python  serve_headless.py --port 0   # 随机端口，写进 runtime.txt
"""
import os
import sys
import time
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from server import app as sapp  # noqa: E402

sapp.WEB_DIR = os.path.join(HERE, "web")


def _runtime(port):
    try:
        os.makedirs(sapp.DATA_DIR, exist_ok=True)
        with open(os.path.join(sapp.DATA_DIR, "runtime.txt"), "w", encoding="utf-8") as f:
            f.write("pid=%d\nport=%d\nurl=http://127.0.0.1:%d/\n"
                    "frozen=%s\nmode=headless\nat=%s\n"
                    % (os.getpid(), port, port, bool(getattr(sys, "frozen", False)),
                       time.strftime("%Y-%m-%d %H:%M:%S")))
    except Exception:
        pass


def main():
    args = sys.argv[1:]
    port = 18600
    if "--port" in args:
        try:
            port = int(args[args.index("--port") + 1])
        except Exception:
            port = 18600

    httpd, port = sapp.serve(port)
    _runtime(port)
    httpd.serve_forever()          # 主线程阻塞，不开任何窗口
    return 0


if __name__ == "__main__":
    sys.exit(main())

# DGX R1 Agent Studio

一台"能真的动手"的 Windows 桌面智能体：列目录、读文件、写文件、跑命令、执行 Python，
每一步的**思考过程**和**代码执行轨迹**都显示在界面上，可展开看完整输出。
算力来自你自己的 DGX（NVIDIA GB10）上的 Ollama，不经过任何第三方云端。

当前版本 **v1.2.0**（2026-12-08）

> v1.2.0 新增：**视觉千问 VLM（qwen3-vl）看图** + **双 DGX 分流**（视觉压空闲机、文本走生产机）
> + **无数据看门狗**（断流 75 秒即中止换线，不再静默卡 10 分钟）。
> 详见 `5_文档/交付_Tailscale设备与VLM部署_v1.2.0.md`。

### 📦 想直接拿走？下载完整交付包

[`完整交付包/DGX-R1-Agent-Studio_v1.2.0_完整包_20261208.zip`](完整交付包/DGX-R1-Agent-Studio_v1.2.0_完整包_20261208.zip)
（41.4 MB）—— 一个 zip 装齐 **前后端源码 + 两种安装包 + 依赖清单 + 测试脚本 + 全部文档**，
另附 `版本与校验.txt`（30 个文件的 SHA256）。`zipfile.testzip()` 通过，包内安装器 SHA256 与磁盘构建产物一致。
只想用软件的话，直接取 `安装包/DGX-R1-Agent-Studio-Setup-v1.2.0.exe`（24.6 MB）双击安装即可。

---

## 一、这一版解决的两个真问题

### 1. 连接被拒绝 `[WinError 10061]` —— 根治

| 旧行为 | 新行为 |
|---|---|
| 配置里写死一条 base，那台机器掉线就永远报 10061 | base 默认留空，启动并行探测 **5 条链路**，按毫秒挑最快 |
| 直接相信配置里存的地址 | 发请求前**硬探 3 秒**，探不通立刻换线并写回配置（自愈） |
| 答题中途断链 = 报错 | 断了自动切备用线路**重发一次**，界面只显示一行"已切到备用线路重试" |
| 默认模型 `qwen3-coder-next:q4_K_M` | 改为 `qwen3-coder:30b`（前者实测会不调工具直接编造执行结果） |

五条链路：直连 Ollama → 内网网关(18940/token) → Tailscale 网关 → 公网 Funnel → 公网机房。

### 2. 不能并行 —— 三个锁

> 详见 [`设计_并行执行架构_v1.1.md`](5_文档/设计_并行执行架构_v1.1.md)

根因是三处硬编码：后端一把全局锁 `_BUSY`、一个全局停止标志 `_STOP`、前端一个全局 `S.busy`。
三者叠加 → 整个进程同时只允许一条对话流，而且点停止会把所有会话一起停掉。

改造成：

- **会话级并行**：不同会话同时跑，互不阻塞；同会话仍串行（否则 SSE 串内容）
- **并发槽 + 排队**：默认 4 槽（`DGX_MAX_PARALLEL` 可调），超出排队并显示位置，不再 429 硬拒
- **精确停止**：`POST /api/stop {id}` 只停目标会话
- **切走不断线**：切到别的会话，原流继续跑完，切回来还能看完整轨迹
- **可观测**：`GET /api/tasks` 及侧栏「并行 N」徽标
- **工具级并行**：模型一轮里要求读多个文件时，只读工具（`list_dir`/`read_file`/
  `search_text`/`fetch_url`）**并发跑**；`write_file`/`run_cmd`/`run_python` 有副作用，
  仍按原顺序串行，避免两个写操作互相踩

实测：三会话同时发问，墙钟 **7.4s**（串行应≈22s），三条全部正常出词；
一轮三个 `read_file` 并发，状态栏显示「并行执行 3 个只读工具…」。

---

## 一之二、v1.2.0：视觉千问 VLM + 双 DGX 分流 + 不卡死

### 看图问答

点输入框左侧「图片」按钮选图，附上问题发送即可。用的是 **`qwen3-vl:30b-a3b-instruct`**（MoE，激活参数 3B）。

实测同一张「红方框 + 蓝圆 + R1 字样」的图：

| 模型 | 首字 | 结论 |
|---|---|---|
| `qwen3-vl:32b`（稠密 33.4B） | 53.1s | ✗ 太慢，弃用 |
| **`qwen3-vl:30b-a3b-instruct`**（MoE） | 10–12s（冷） / 4.2s（热） | ✓ 采用 |

### 为什么分两台机器

| 通道 | 落点 | 理由 |
|---|---|---|
| 文本 / 工具调用 | `spark-a8d2`（生产机） | 同网段 **1ms**，只做轻量文本 |
| 图片 / 视觉 | `spark-d69d`（新机，`100.81.101.18`） | GPU 1%、104GB 空闲，20GB 的 VLM 随便吃，**不碰跑着 26 个容器的生产机** |

选路按**人工设定的优先级**，不按延迟排序 —— 延迟最低的往往正是那台不该被压的生产机。

### 不会卡住的四道闸

| 闸 | 行为 |
|---|---|
| 选路不写死 | 每池 5–9 条候选并行探测：局域网 / Tailscale 域名 / Tailscale IP / 网关 / 公网 Funnel |
| 发请求前硬探 | 保存的 base 再探 3 秒，不通立刻换线（不再把 10061 甩给用户） |
| **无数据看门狗** | 首字节 180s、出字后两包间隔 75s 无数据 → 抛错换线重试；旧代码会静默等 600s，那才是「卡住」 |
| 冷启动有交代 | 先推「正在唤醒视觉模型，首次 10–60 秒」并后台预热；模型闲置 10 分钟自动卸载，不常驻占显存 |

> ⛔ 踩过的坑：视觉请求的落点**绝不能写回** `config.json` 的 `base`。一旦写回，下一句纯文本就会
> 跑去 Tailscale 中继的空闲机，实测 65 秒才出字 —— 表现就是「卡住」。`base` 只记录文本通道。

---

## 二、怎么用

```
双击「DGX R1 Agent Studio」
```

第一次打开会并行探测链路（1~3 秒），左下角显示当前用的是哪条。
右上角下拉里列出 DGX 上全部 7 个模型，选哪个都能直接聊：

| 模型 | 大小 | 用途 |
|---|---|---|
| `qwen3-coder:30b` | 18.6 GB | 代码，**默认** |
| `deepseek-r1:70b` | 42.5 GB | 推理，带思考过程 |
| `qwen3-vl:30b-a3b-instruct` | 19.6 GB | 视觉，可看图 |
| `qwen3-coder-next:q4_K_M` | 51.7 GB | 代码，大；不推荐做默认 |
| `r1forge-qwen3coder-q4-k-s` | 17.5 GB | 蒸馏版，快 |
| `r1forge-qwen3coder-q3-k-m` | 14.7 GB | — |
| `r1forge-qwen3coder-q2-k` | 11.3 GB | 最省显存 |

### 并行怎么用

1. 在会话 A 里提问（它会一直跑）
2. **不用等**，直接点左上「＋ 新建对话」，在会话 B 里再问
3. 侧栏两个会话都会出现蓝色脉冲点，标题旁显示「并行 2」
4. 想在 A 里停止，切回 A 点停止 —— B 不受影响

---

## 三、目录结构（本仓库 = 完整交付）

```
README.md                     本文件
版本与校验.txt                30 个文件的 SHA256 + 体积
源码/
  main.py                     程序入口（pywebview 原生窗口，不可用时回落浏览器）
  installer.py  installer.spec  DGX-R1-Agent-Studio.spec  app.ico  _make_icon.py
  server/
    app.py                    HTTP 服务 + SSE + 并发任务表 + 会话/配置
    agent.py                  Agent 主循环（工具调用回路 + 只读工具并发）
    llm.py                    双池选路（文本/视觉）+ 无数据看门狗 + 预热
    tools.py                  文件/命令/执行 Python 等工具
    app.py.bak_dgxfix_20261201 历史备份
  web/
    index.html  app.js  app.css  seed_sessions.json   前端（无框架，纯 JS）
安装包/
  DGX-R1-Agent-Studio-Setup-v1.2.0.exe      24.6 MB（带卸载项）
  DGX-R1-Agent-Studio_免安装单文件.exe      17.0 MB（绿色版）
3_依赖与构建/
  依赖清单.md  requirements.txt  构建说明.md
4_测试与验收/
  _e2e_vlm.py  _vlm_compare.py  vlm_probe.py  probe.png  验收记录.md
5_文档/
  使用说明.txt  交付_Tailscale设备与VLM部署_v1.2.0.md  设计_并行执行架构_v1.1.md
完整交付包/
  DGX-R1-Agent-Studio_v1.2.0_完整包_20261208.zip   41.4 MB（上述全部的一键归档）
截图/                         界面截图
```

## 四、自己打包

```bash
pip install pyinstaller pywebview
cd 源码
python -m PyInstaller DGX-R1-Agent-Studio.spec --noconfirm --clean
# 产物：dist/DGX-R1-Agent-Studio.exe

# 安装程序（需先把 exe 和说明文档放进 源码/payload/）
python -m PyInstaller installer.spec --noconfirm --clean
```

## 五、数据在哪

```
%APPDATA%\DGX-R1-Agent-Studio\
  config.json     链路、模型、温度、窗口尺寸
  sessions.json   对话历史
  runtime.txt     本次启动端口（排障用）
```

## 六、免责与边界

- 工具的**写文件 / 跑命令**会真的动本机文件与进程，界面上每一步都有轨迹可查，请自己看清楚再放行。
- 本程序不读系统代理（内部强制 `ProxyHandler({})`），所以 10061 只可能是目标不在线或网络层不通。
- 模型跑在 DGX 上，本机只是客户端；DGX 关机则无法对话。

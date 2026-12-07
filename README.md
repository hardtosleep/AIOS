# AIOS 调度优化 · 大作业仓库

## 1. 我们在做什么

操作系统课大作业：在开源项目 [AIOS](https://github.com/agiresearch/AIOS) 的内核里，把「只有 FIFO 和一个坏掉的 RR」的调度层，改成 **多级反馈队列 MLFQ**（OS 课本经典算法），再加一点资源约束，然后做实验对比。

要交的三件活：

1. 新调度器 `MLFQScheduler`：多级队列 + 时间片递减 + 优先级升降级 + 老化防饥饿
2. 资源感知最小集：LLM 并发名额 + Token 预算/记账
3. 「时间片大小 vs 上下文切换开销」定量实验 + FIFO / RR / MLFQ 对比报告

> 我们**不发明算法**。创新点是「把 MLFQ 落到 AIOS 的 syscall 调度层」+「补上官方和论文都没做的切换开销实验」。

---

## 2. 一次性准备

| 要装 | 具体要求 |
|---|---|
| Python | **3.10 或 3.11**。❗不要用 3.12 / 3.13，AIOS 不支持 |
| Git | 任意版本 |
| uv | 装依赖用（`pip install uv` 或按官网装）。❗**内核依赖别用 pip 装**，会卡在版本回溯和临时文件报错 |
| Ollama | 本地模型，免费。装官网系统版即可；也可把便携版解压到仓库的 `ollama\` 目录（不上传，太大） |
| 模型 | 装完 Ollama 先跑一次 `ollama pull qwen3:1.7b`（约 1.3 GB） |
| 显卡 | 有 GPU 最好（RTX 4060 8G 实测够用），没 GPU 也能跑，只是慢 |

仓库放哪个盘都行，两个 `.bat` 会自己找路径，**不用改代码**。

---

## 3. 三步跑起来

**第 0 步｜clone 后建虚拟环境、装依赖**（在仓库根目录开 PowerShell）：

```powershell
py -3.10 -m venv venv
.\venv\Scripts\python.exe -m pip install -e .\Cerebrum
uv pip install --python ".\venv\Scripts\python.exe" -r .\AIOS\requirements-runtime.txt
```

第一条建环境，第二条装 SDK，第三条装内核启动必需包（约 3–5 GB，10–30 分钟）。
❗不要用 `AIOS/requirements.txt`（含 GitHub 直装，国内会失败），也别用 `requirements-local.txt`（已废弃）。

**第 1 步｜启动模型服务**：双击 `start-ollama.bat`，黑窗口**保持开着**。

**第 2 步｜启动内核**：另开一个窗口双击 `start-kernel.bat`，同样保持开着。看到 `All components initialized successfully` 就成了。

**第 3 步｜自检**：

```powershell
.\venv\Scripts\python.exe verify_kernel.py all --agents 3
```

看到 `=== RESULT: PASS ===`、3 个 agent 都返回 `AIOS OK`，环境就没问题了。
浏览器开 <http://127.0.0.1:8000/docs> 能看到全部接口。

> 两个窗口都按 `Ctrl+C` 才是停止。先关内核、再关 Ollama。

---

## 4. 仓库里有什么（只列你要用的）

| 路径 | 是什么 |
|---|---|
| `README.md` | 本页 |
| `.gitignore` | 自动挡掉 venv / 模型 / 日志，别删 |
| `AIOS/` | 上游内核源码 —— **我们主要改这里** |
| `AIOS/aios/config/config.yaml` | 我们改过的配置：只留 `qwen3:1.7b`、`use_context_manager: false`，无密钥 |
| `AIOS/requirements-runtime.txt` | 真正能装成功的依赖清单 |
| `Cerebrum/` | 上游 SDK 源码（Agent 端） |
| `start-ollama.bat` / `start-kernel.bat` | 两个启动脚本 |
| `verify_kernel.py` | 一键自检脚本 |
| `AIOS/aios/scheduler/rr_scheduler_fixed.py` | **新增**：修好上游 TypeError 的 RR 对照组（v2：时间片用尽回队轮转） |
| `AIOS/aios/scheduler/mlfq_scheduler.py` | **新增**：MLFQ 调度器（v2：异步派发 + 单请求时间片 + 真抢占 + 准入） |
| `AIOS/aios/scheduler/admission.py` | **新增**：资源感知准入（并发名额 + 每 Agent Token 预算/记账） |
| `AIOS/aios/scheduler/metrics.py` | **新增**：内核指标采集（完成点 W/T 打点 + 切换开销 + JSONL 异步落盘） |
| `experiments/` | **新增**：模拟负载 + 指标打点 + E2–E5 实验脚本 + 绘图 |
| `experiments/e6_demo.py` | **新增**：真实 Ollama 后端的长短请求混合演示 |
| `push-to-github.bat` | 组长首次推送用的脚本，**组员不用管** |

`venv/`、`ollama/`、`ollama-models/`、各种 `.zip` / `.log` 都是**本机生成的大文件，不在仓库里**，每人自己装。

---

## 5. 改代码从哪下手

| 要做的 | 位置 |
|---|---|
| **切换调度策略** | `AIOS/aios/config/config.yaml` 的 `scheduler.policy`：`fifo`（默认）/ `rr` / `rr_fixed` / `mlfq`。改完重启内核 |
| MLFQ 算法本体 | `AIOS/aios/scheduler/mlfq_scheduler.py`。只改 `_select_level` / `_account` / `_maybe_boost` 三个钩子，**别动构造签名**（接口已冻结） |
| RR 对照组 | `AIOS/aios/scheduler/rr_scheduler_fixed.py`。上游原文件 `rr_scheduler.py` **保持不动**，用于对比复现缺陷 |
| 实验参数 | 命令行传，见第 7 节；也可改 `config.yaml` 的 `scheduler.mlfq` 段 |
| 加指标 | `experiments/metrics.py` 的 `summarize()`，输出列同时进 CSV 和 Markdown |
| 抢占 / 上下文 | `AIOS/aios/context/simple_context.py`（`generate_response_with_interruption` + `context_dict`） |

> ⚠️ 别绕过 `launch.build_policy_scheduler()` 直接 `new` 调度器。工厂会补上四个全局队列 getter，绕过的话四个调度线程会全崩，而 `/status` 仍然返回 200（假健康）。

---

## 6. 已经验证过的事实

- ✅ **FIFO 可用**：3 个并发 Agent 全部 HTTP 200，返回 `AIOS OK`。
- ✅ **MLFQ 可用**：`policy: mlfq` 启动，内核日志打印 `🕒 Scheduler policy: mlfq`，3 个并发真实请求全部 200。
- ❌→✅ **上游 RR 确实坏的**：`rr_scheduler.py:181` 抛 `TypeError: 'LLMSyscall' object is not iterable`，实测 0/8 完成；`rr_scheduler_fixed.py` 修好后 8/8 完成。**上游原文件不动**，方便报告里对比。
- ❌→✅ **四个时间指标列表原本是 `[]`**（等待/周转/开始/结束全空），因为 `syscall.py` 的 `if done: break` 在 append 之前。**v2 已修**（append 提前到 break 之前），真实内核也能读到 W/T；`experiments/metrics.py` 仍直接从 syscall 对象读时间戳做双保险。
- ❌→✅ **上游恢复链路是断的**：`simple_context.py` LiteLLM 路径只存不取、`syscall.py` 每次重试 pid+1 导致 `context_dict[pid]` 永远对不上，还调用了两个不存在的方法（`_get_completion_response` / `process_streaming_completion_response`，一调用就 AttributeError）。**v2 全部修复**：稳定 pid + `load_context` 回填 assistant 续写 + 正确方法名，E6 实测长请求被切断后能续出完整文本。
- ⚠️ **`config_manager.py` 原本不带 encoding 读 YAML**：中文注释在 Windows GBK 环境下直接 `UnicodeDecodeError`，已改为显式 `utf-8`。
- ❌→✅ **上下文管理路径还有两个上游雷**（E6 实测踩到）：`adapter.py:844` 传 `api_base` 但 `SimpleContextManager` 签名没有（TypeError）；`adapter.py:420` 引用 litellm 1.108.4 不存在的 `exceptions.NotFound`（AttributeError 掩盖原始错误）。均已修（补参数透传 / 改 `NotFoundError`）。
- ⚠️ **Windows GBK 控制台会吞内核报错**：日志 emoji print 崩溃把真实初始化错误盖住，`start-kernel.bat` 已设 `PYTHONIOENCODING=utf-8`。
- ⚠️ **真实后端别用太细的时间片**：quantum 0.5s 下长请求被切 44–66 片，Ollama llama-server 在 Windows 上端口复用崩溃；E6 演示用 2.0s。qwen3 思考模式需 `/no_think`（脚本已内置）。
- ⚠️ **配置里只能留已拉取的模型**：`adapter.py:475` + `utils.py:378` 要求 config 里所有模型都可用，留着没拉的 `qwen3:4b` 不会在启动时报错，会在**第一次推理**才返回 500。
- ⚠️ **`/status` 200 不代表调度器活着**：线程崩了状态照样 ok，要看内核日志有没有 `Exception in thread process_llm_requests`。

---

## 7. 跑实验（不用起内核算）

```powershell
# 接口契约自检（10 项）：改完代码先跑这个
.\venv\Scripts\python.exe experiments\verify_schedulers.py

# E2 三策略对比（v2 异步派发，串行推理：最能体现 MLFQ 的价值）
.\venv\Scripts\python.exe experiments\run_experiments.py `
    --scenario poisson --profile typed --n 48 --agents 6 `
    --rate 20 --max-concurrency 1 --base-quantum 0.2 --boost-interval 2 `
    --rr-max-batch 1 --time-slice 0.5 --save-cost 0.01 --restore-cost 0.01 `
    --repeats 5 --out experiments\results_e2

# E3 饥饿与老化（长任务占 60%，老化开/关）
.\venv\Scripts\python.exe experiments\run_e3.py --repeats 3

# E4 切换开销曲线（核心实验：quantum × levels 网格 + 切换成本扫描）
.\venv\Scripts\python.exe experiments\run_e4.py --repeats 3

# E5 准入控制（并发名额扫描 + Token 预算 + 消融）
.\venv\Scripts\python.exe experiments\run_e5.py --repeats 3

# 出图（需要先装 matplotlib：uv pip install --python .\venv\Scripts\python.exe matplotlib）
.\venv\Scripts\python.exe experiments\plot_results.py

# 复现上游 RR 崩溃
.\venv\Scripts\python.exe experiments\run_experiments.py --policies rr --n 8 --repeats 1

# 复现 v1 整批同步派发的历史数据（results_serial/）
.\venv\Scripts\python.exe experiments\run_experiments.py `
    --scenario poisson --profile typed --n 48 --agents 6 `
    --rate 20 --max-concurrency 1 --base-quantum 0.2 --boost-interval 2 `
    --sync-dispatch --repeats 3 --out experiments\results_serial
```

结果写到 `--out` 目录：`summary.csv`、`summary.md`、`raw_<policy>.csv`、`workload.csv`；
E4 另有 `grid.csv` / `overhead.csv`；图在 `experiments/results_figures/`。
完整数据与分析见 **`experiments/REPORT.md`（实验报告）**。

> ⚠️ 实验里 FIFO 的 `batch_interval` 调到了 0.05s。默认 1.0s 会让它每轮空等一秒，测出来的是等待而非策略差异。要复现真实默认行为就加 `--fifo-batch-interval 1.0`。
>
> ⚠️ v2 起 MLFQ 默认**异步派发 + 准入控制名额**：并发限制在调度器准入点生效；FIFO/RR 对照组的名额由 Mock 信号量模拟（它们本来就把请求直接压给后端）。`results/` 与 `results_serial/` 是 v1 历史数据，读法见 `experiments/results/NOTES.md`。

---

## 8. 分工与排期

| 成员 | 主要负责 |
|---|---|
| A | 调度算法：MLFQScheduler（多级队列、升降级、老化、准入控制） |
| B | 资源记账与可观测性：并发名额、Token 预算、指标打点 |
| C | 实验评测：模拟负载、三种策略对比、切换开销实验 |
| D | 集成与交付：Agent 示例、端到端跑通、出图、文档与汇报 |

| 周 | 目标 |
|---|---|
| W1 | ✅ 已完成：环境部署 + 内核跑通（就是本仓库） |
| W2 | ✅ 已完成：RR 对照组、`MLFQScheduler` 接口冻结、MockLLM 模拟负载与指标打点 |
| W3 | ✅ 已完成：异步派发、单请求时间片 + 真抢占、上下文恢复闭环、准入接进内核 |
| W4 | ✅ 已完成：E2–E5 全面实验、切换开销曲线、消融、出图 |
| W5 | ✅ 已完成：E6 端到端验证、实验报告（`experiments/REPORT.md`） |

---

## 8.5 真实后端端到端（E6）

1. `config.yaml`：`scheduler.policy: mlfq`、`llms.use_context_manager: true`、`scheduler.mlfq.base_quantum: 2.0`（Windows 下 0.5 会切太碎导致 Ollama 崩溃，见 §6）；
2. 双击 `start-ollama.bat`、`start-kernel.bat`；
3. `.\venv\Scripts\python.exe verify_kernel.py all --agents 3` → 应 PASS，且 `waiting_times` / `turnaround_times` **不再为空**（上游缺陷已修）；
4. `.\venv\Scripts\python.exe experiments\e6_demo.py --long-tokens 300` → 短请求单片先完成、长请求约 6 片续跑出完整文章（prompt 已内置 `/no_think`）；
5. 演示完把 `policy` 改回 `fifo`、`use_context_manager` 改回 `false`（默认安全配置）。

实测存档与完整分析见 `experiments/REPORT.md` §8 与 `experiments/results_e6/`。

---

## 9. 几件别忘的事

1. **别提交** `venv/`、`ollama/`、`ollama-models/`、`*.zip`、`*.log` —— `.gitignore` 已挡住，别用 `git add -f` 硬加。
2. **往 `config.yaml` 填了真实 API key 就不要 commit**（目前全是空的，安全）。
3. `start-kernel.bat` 里 4 个离线环境变量别删 —— 删了启动会卡约 2 分钟去连被墙的地址。
4. 本机全局代理会接管 localhost：服务没起时表现为 **502** 而不是「连接被拒」，别误判成环境坏了。

---

## 10. 版本与出处

| | |
|---|---|
| 课程仓库 | <https://github.com/hardtosleep/AIOS.git> |
| 上游 AIOS | <https://github.com/agiresearch/AIOS> · main `292d98f`（2026-07-20） |
| 上游 Cerebrum | <https://github.com/agiresearch/Cerebrum> · main `ab7e434`（同日），包名 `aios-agent-sdk 0.0.3` |
| 验证环境 | Windows 原生（不用 WSL / Docker）、Python 3.10.11、Ollama v0.40.16、`qwen3:1.7b` |

本项目是课程二次开发，不是官方仓库；上游 LICENSE 见各自目录。

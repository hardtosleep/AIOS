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
| `push-to-github.bat` | 组长首次推送用的脚本，**组员不用管** |

`venv/`、`ollama/`、`ollama-models/`、各种 `.zip` / `.log` 都是**本机生成的大文件，不在仓库里**，每人自己装。

---

## 5. 改代码从哪下手

| 要做的 | 位置 |
|---|---|
| 加新调度器 | 在 `AIOS/aios/scheduler/` 新建 `mlfq_scheduler.py`，照 `base.py` 的 `BaseScheduler` 接口写（`get_llm_syscall` / `process_llm_requests` / `start` / `stop`） |
| 让内核能选 MLFQ | `AIOS/runtime/launch.py:237-275` 的 `if/else` —— 现在靠 `llms.use_context_manager` 硬切 FIFO / RR，**没有策略注册表**，加一个分支就行 |
| 修 RR 对照组 | `AIOS/aios/scheduler/rr_scheduler.py:181` 把单个 `LLMSyscall` 传给期望 list 的批量函数，会抛 `TypeError`。**新建 `rr_scheduler_fixed.py`，别改上游原文件** |
| 采指标 | `AIOS/aios/syscall/syscall.py` 里 `if done: break` 在 append 之前，返回的四个时间列表全空 → 我们自己打点 |
| 抢占 / 上下文 | `AIOS/aios/context/simple_context.py`（`generate_response_with_interruption` + `context_dict`） |

---

## 6. 已经验证过的事实

- ✅ **FIFO 可用**：3 个并发 Agent 全部 HTTP 200，返回 `AIOS OK`。
- ❌ **RR 开箱是坏的**：把 `use_context_manager` 改成 `true` 就会走 RR，请求全超时。修好前别开。
- ✅ **本地 Ollama 支持流式中断并保存部分文本**，但 LiteLLM 路径没调 `load_context`，断点续跑没闭环 → 这是我们可以补的增量。
- ✅ **四个时间指标列表实测是 `[]`**（等待/周转/开始/结束时间全空），所以实验指标必须自己采，截图就是现成的报告证据。
- ⚠️ **配置里只能留已拉取的模型**：`adapter.py:475` + `utils.py:378` 要求 config 里所有模型都可用，留着没拉的 `qwen3:4b` 不会在启动时报错，会在**第一次推理**才返回 500。

---

## 7. 分工与排期

| 成员 | 主要负责 |
|---|---|
| A | 调度算法：MLFQScheduler（多级队列、升降级、老化、准入控制） |
| B | 资源记账与可观测性：并发名额、Token 预算、指标打点 |
| C | 实验评测：模拟负载、三种策略对比、切换开销实验 |
| D | 集成与交付：Agent 示例、端到端跑通、出图、文档与汇报 |

| 周 | 目标 |
|---|---|
| W1 | ✅ 已完成：环境部署 + 内核跑通（就是本仓库） |
| W2 | 修 RR 对照组、冻结 `MLFQScheduler` 接口、搭好 MockLLM 模拟负载 |
| W3 | 实现 MLFQ 主体 + 抢占 / 上下文切换 |
| W4 | 全面实验、出图、补资源感知最小集（有余力才做） |
| W5 | 端到端验证、报告收尾（只有 4 周就并进 W4 末） |

---

## 8. 几件别忘的事

1. **别提交** `venv/`、`ollama/`、`ollama-models/`、`*.zip`、`*.log` —— `.gitignore` 已挡住，别用 `git add -f` 硬加。
2. **往 `config.yaml` 填了真实 API key 就不要 commit**（目前全是空的，安全）。
3. `start-kernel.bat` 里 4 个离线环境变量别删 —— 删了启动会卡约 2 分钟去连被墙的地址。
4. 本机全局代理会接管 localhost：服务没起时表现为 **502** 而不是「连接被拒」，别误判成环境坏了。

---

## 9. 版本与出处

| | |
|---|---|
| 课程仓库 | <https://github.com/hardtosleep/AIOS.git> |
| 上游 AIOS | <https://github.com/agiresearch/AIOS> · main `292d98f`（2026-07-20） |
| 上游 Cerebrum | <https://github.com/agiresearch/Cerebrum> · main `ab7e434`（同日），包名 `aios-agent-sdk 0.0.3` |
| 验证环境 | Windows 原生（不用 WSL / Docker）、Python 3.10.11、Ollama v0.40.16、`qwen3:1.7b` |

本项目是课程二次开发，不是官方仓库；上游 LICENSE 见各自目录。

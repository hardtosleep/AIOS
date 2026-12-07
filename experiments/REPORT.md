# AIOS 调度器二次开发实验报告

> 课程大作业 · 基于 [agiresearch/AIOS](https://github.com/agiresearch/AIOS) 的 MLFQ 调度 + 资源感知准入 + 上下文切换开销分析
> 设计文档：`AIOS大作业设计文档.md`（v2.0，本地保留，不入库）
> 本报告所有数字均来自 `results_e2/` ~ `results_e5/` 的 CSV（固定 seed、多次重复取均值），可用第 10 节命令复现。

---

## 1. 结论摘要

1. **MLFQ 显著改善交互响应**：单并发名额下，平均等待比 FIFO 低 **75%**（4.94s vs 20.14s），P95 等待低 **74%**（9.60s vs 36.53s）；代价是长任务周转变慢、切换开销吃掉约 22% 的有效算力。
2. **老化（aging）是防饥饿的关键**：长任务占 60% 的负载下，开老化比关老化把最大等待再压低 **38%**（11.98s vs 19.43s），代价是长任务周转 +6.5%。
3. **切换开销存在可量化的权衡曲线**（E4，核心创新）：quantum 0.25→4s，有效算力比 0.70→1.00、平均等待 5.6→20.3s，反向单调；**推荐区间 quantum 0.5–1s**（切换吃掉 7–16% 算力，等待仍比 FIFO 低 38–59%）。队列层数是次要变量（2/3/4 层差异 <2%）。
4. **资源感知准入有效**：并发名额扫描下 MLFQ 吞吐随名额线性扩展（1.09→5.41 req/s），同时 P95 等待始终低于 FIFO；Token 预算能硬性拦住超额 Agent（预算 500 时 48 个请求只放行 18 个）。
5. **真实后端端到端验证通过**（E6）：本地 Ollama qwen3:1.7b 上，长请求被时间片切断后续跑出完整文本，短请求优先完成；上游四个时间指标列表修复后不再为空。

---

## 2. 实验环境与指标口径

| 项 | 值 |
|---|---|
| 机器 | Windows 11 x64，Python 3.10.11（`venv/`） |
| 模拟后端 | `experiments/mock_llm.py`（Sleep 模拟推理，可配 tokens/s、save/restore 成本、切片粒度 5ms） |
| 真实后端 | Ollama 便携版 + `qwen3:1.7b`（仅 E6） |
| 随机种子 | 7（负载生成固定），主对比 E2 重复 5 次，E3/E4/E5 重复 3 次 |
| 并发语义 | MLFQ+准入：名额由调度器准入层把关；FIFO/RR/无准入消融：名额由 Mock 信号量模拟（硬件槽位） |

**指标定义**（直接从 syscall 时间戳采集，`experiments/metrics.py` / `aios/scheduler/metrics.py`）：

- 等待 W = 首次派发时刻 − 到达时刻（`start_time − created_time`）；
- 周转 T = 完成时刻 − 到达时刻（`end_time − created_time`）；
- 吞吐 = 完成数 / 墙钟时长；Jain 公平指数按各 Agent 服务时间计算；
- 有效算力比 = 实际执行时长 / (实际执行时长 + save/restore 总成本)；
- 被抢占后重新排队的等待计入 T，不重复计入 W（口径与上游 syscall 时间戳一致）。

**Mock 中断契约**：时间片用完或被抢占 → 返回 `finished=False`、状态 `suspending`、**不置 event**，调度器把同一对象重新入队；恢复时按 pid 取回剩余时长继续累计。真实适配器路径则置 event、由 executor 以稳定 pid 重提交，调度器检测到 `event.is_set()` 就不再重复入队（避免双重执行）。

---

## 3. E1 接口契约自检（10/10 通过）

`python experiments/verify_schedulers.py`，全部通过：

| # | 检查项 |
|---|---|
| 1–5 | FIFO/RR_fixed/MLFQ 基本完成性、批模式兼容、统计字段、快照接口（v1 冻结接口不回归） |
| 6 | MLFQ 中断-恢复：0.3s 任务、quantum 0.05 → switches≥1、resumes≥1、最终完成、实际执行时长不膨胀 |
| 7 | MLFQ 抢占：高层短请求抢占低层长请求，双方 preemptions 计数≥1 |
| 8 | 准入并发上限：8 任务 conc 2 → max_inflight≤2、denied≥1 |
| 9 | Token 台账：预算 10000 → used>0、remaining<10000 |
| 10 | RR_fixed 真轮转：max_batch=1、0.3s 任务 → requeues≥1 |

---

## 4. E2 三策略对比（主实验）

负载：Poisson 到达 rate=20/s，n=48，6 Agent，typed 混合（短 28 / 中 6 / 长 14，总服务时长 12.92s），**并发名额 1**（单卡串行推理，最能体现调度策略差异），quantum 0.2s、boost 2s、save/restore 各 0.01s，重复 5 次。

| 策略 | 完成 | 平均等待(s) | P95 等待(s) | 平均周转(s) | 吞吐(req/s) | Jain | 长/短周转比 |
|---|---|---|---|---|---|---|---|
| fifo | 48/48 | 20.14 ±0.23 | 36.53 | 21.01 | 1.135 | 0.992 | 0.99 |
| rr_fixed | 48/48 | 8.54 ±0.06 | 15.68 | 19.82 | 1.074 | 0.736 | 4.57 |
| **mlfq** | 48/48 | **4.94 ±0.04** | **9.60** | 23.67 | 0.947 | 0.759 | 4.07 |

按任务类型的平均周转（首轮 raw 数据）：

| 策略 | 短任务 | 中任务 | 长任务 |
|---|---|---|---|
| fifo | 20.54s | 27.31s | 20.29s |
| rr_fixed | **8.67s** | 24.98s | 39.83s |
| mlfq | 11.50s | 28.86s | 46.14s |

**分析**

- FIFO 在单名额下退化为纯 FCFS：短任务排在长任务后面，等待分布被长任务拖尾（P95 36.5s）。Jain 高只是「 everyone 一样惨」的公平。
- MLFQ 把平均等待压到 FIFO 的 1/4、P95 的 1/4，短任务周转 −44%；代价是长任务周转 +127%（被反复降级/抢占）——**MLFQ 用长任务换短任务**，与教科书结论一致。
- RR_fixed（slice 0.5s、max_batch=1 真轮转）短任务周转最好（8.67s），因为 0.5s 切片恰好覆盖绝大多数短任务、且轮转无降级惩罚；但它的平均等待（8.54s）仍高于 MLFQ——MLFQ 的优先级队列让短任务更早拿到首个名额。
- MLFQ 吞吐最低（0.947）：180 次切换 × 0.02s = 3.6s 切换成本（有效算力比 0.782），加上准入拒绝后的重试开销。这是响应性的真实代价，E4 定量刻画。

插图：`results_figures/fig_e2_turnaround_by_kind.png`、`fig_e2_wait_throughput.png`。

---

## 5. E3 饥饿与老化

负载：n=60，**长任务占 60%**，并发名额 1，quantum 0.2s，boost 2s，重复 3 次。

| 策略 | 完成 | 最大等待(s) | P95 等待(s) | 短任务周转(s) | 长任务周转(s) |
|---|---|---|---|---|---|
| fifo | 60/60 | 70.79 | 65.91 | 33.48 | 36.61 |
| rr_fixed | 60/60 | 22.94 | 21.97 | 11.21 | 66.22 |
| mlfq_aging_on | 60/60 | **11.98** | **11.36** | 12.82 | 69.19 |
| mlfq_aging_off | 60/60 | 19.43 | 18.25 | 10.80 | 65.02 |

**分析**

- 无老化时，长任务沉底后只能等高层队列空闲，最大等待 19.4s；开老化（每 2s 全员提升回 Q0）把最大等待压到 11.98s（**−38%**），P95 同步下降——老化确实在防饥饿。
- 老化的代价：长任务被频繁拉回 Q0 又被打断，周转 65.02→69.19s（+6.5%），切换次数 97→323 次。
- FIFO 的最大等待 70.8s 就是「长任务 convoy」的直观体现；RR 靠轮转天然无饥饿，但长任务周转最差之一（66.2s）。

插图：`fig_e3_starvation.png`。

---

## 6. E4 上下文切换开销曲线（核心创新）

负载：n=48、并发名额 1、rate 20/s、重复 3 次。两组扫描：
① quantum ∈ {0.25, 0.5, 1, 2, 4}s × levels ∈ {2, 3, 4}（每次切换 save+restore 共 0.04s）；
② 每次切换成本 ∈ {0, 0.02, 0.1, 0.2}s（quantum 0.5、levels 3）。

### 6.1 quantum × levels 网格（levels=3 代表行，其余层数差异 <2%）

| base quantum | 完成 | 切换次数 | 切换总成本(s) | 有效算力比 | 平均等待(s) | P95 周转(s) |
|---|---|---|---|---|---|---|
| 0.25s | 48/48 | 136 | 5.43 | **0.704** | **5.61** | 47.29 |
| 0.5s | 48/48 | 60 | 2.39 | 0.844 | 8.30 | 44.38 |
| 1.0s | 48/48 | 24 | 0.96 | 0.931 | 12.55 | 41.91 |
| 2.0s | 48/48 | 9 | 0.36 | 0.973 | 18.96 | 40.98 |
| 4.0s | 48/48 | 0 | 0.00 | 1.000 | 20.32 | 38.89 |
| fifo_ref | 48/48 | 0 | 0.00 | 1.000 | 20.32 | 38.76 |
| rr_fixed_ref（slice 0.5） | 48/48 | 60 | 2.39 | 0.844 | 8.74 | 44.23 |

### 6.2 切换成本扫描（quantum 0.5、levels 3，切换次数恒 ≈60）

| 每次切换成本(s) | 有效算力比 | 平均等待(s) | P95 周转(s) |
|---|---|---|---|
| 0 | 1.000 | 8.01 | 41.01 |
| 0.02 | 0.915 | 8.18 | 43.21 |
| 0.1 | 0.683 | 8.61 | 48.02 |
| 0.2 | **0.520** | 9.09 | 53.64 |

### 6.3 分析

1. **两条曲线反向单调**：quantum 从 0.25→4s，有效算力比 0.70→1.00（切换次数 136→0），平均等待 5.6→20.3s、P95 周转 47.3→38.9s。quantum=4s 时所有任务一个时间片内跑完，MLFQ 退化为 FIFO（两行数字几乎重合）——这是曲线自洽性的最好证明。
2. **推荐区间 quantum 0.5–1s**：有效算力比 0.84–0.93（切换吃掉 7–16%），平均等待 8.3–12.6s，仍比 FIFO 低 38–59%。quantum 0.25s 虽然等待最短，但 30% 算力花在切换上，得不偿失。
3. **层数（levels）是次要变量**：2/3/4 层在同 quantum 下差异 <2%。因为降级主要发生在前两级，更深的队列很少被用到——工程上 3 层足够，不必追加深队列。
4. **切换成本是线性放大器**：成本 0→0.2s，有效算力比 1.00→0.52（60 次切换 × 0.2s = 12s ≈ 负载本身 12.9s）。这解释了为什么真实系统里 KV-cache 快照/恢复的实现效率直接决定小 quantum 是否可用。
5. RR_fixed（slice 0.5）与 MLFQ q0.5 的切换次数、成本几乎相同（60 次 / 2.39s），但 MLFQ 等待略低（8.30 vs 8.74s）——优先级队列在同等切换预算下买到更好的响应。

插图：`results_figures/fig_e4_grid.png`（双面板：有效算力比 / P95 周转 vs quantum）、`fig_e4_overhead.png`（成本扫描双轴）。

---

## 7. E5 资源感知准入与消融

负载：n=48、rate 25/s、Token 生成速度 200/s、重复 3 次。

### 7.1 并发名额扫描（名额 = 「核数」抽象）

| 名额 | MLFQ 吞吐 | FIFO 吞吐 | RR_fixed 吞吐 | MLFQ P95 等待 | FIFO P95 等待 | MLFQ Jain |
|---|---|---|---|---|---|---|
| 1 | 1.09 | 1.14 | 1.17 | 8.87s | 36.92s | 0.776 |
| 2 | 2.25 | 2.35 | 1.18 | 4.13s | 16.60s | 0.755 |
| 3 | 3.29 | 3.04 | 1.11 | 2.43s | 11.92s | 0.722 |
| 5 | 5.41 | 4.63 | 1.16 | **1.11s** | 6.62s | 0.617 |

- MLFQ 吞吐随名额近线性扩展（1.09→5.41，≈5×），且每个名额档位的 P95 等待都远低于 FIFO；名额 5 时 MLFQ 吞吐反超 FIFO 17%。
- RR_fixed 吞吐恒 ≈1.1：`max_batch=1` 的轮转实现一次只派发一个请求，名额再多也用不上——这是该对照组的实现语义，不是硬件限制。
- Jain 随名额增加而下降（0.776→0.617）：名额越多，MLFQ 越激进地偏向短任务，Agent 间服务时间差异拉大。公平与响应性的权衡再次显形。
- `denied_concurrency` 计数（如 c1 时 6.2 万次）是**非阻塞准入的重试次数**，不是被拒请求数——被拒请求重新入队下轮再试，最终全部完成（48/48）。

### 7.2 Token 预算

| 变体 | 完成 | 吞吐 | 预算拒绝次数 |
|---|---|---|---|
| mlfq_c2_budget_off | 48/48 | 2.24 | 0 |
| mlfq_c2_budget_500 | **18/48** | 0.30 | ≈10.5 万 |

每 Agent 预算 500 Token（6 Agent 共 3000），负载总需求 ≈2584 Token 但分布不均：多数 Agent 提前耗尽预算，后续请求被硬性拒绝（重试计数暴涨）。**预算机制按设计工作**——超额即拒，不放行、不透支；18/48 的完成率正是「预算不足时拒绝服务」的预期表现，而非调度缺陷。

### 7.3 消融（并发 2）

| 变体 | P95 等待(s) | Jain | 说明 |
|---|---|---|---|
| mlfq_c2（完整） | **4.13** | 0.755 | 基线 |
| mlfq_c2_no_aging | 6.25 | 0.737 | 关老化：尾部等待 +51% |
| mlfq_c2_no_admission | 5.98 | 0.699 | 关准入（名额改由 Mock 信号量模拟）：P95 +45%、公平更差 |

两个组件都有可测量的独立贡献；准入层的价值在于**在派发点把关**（拒绝不占名额、不阻塞队头），而不是事后排队。

插图：`fig_e5_concurrency.png`、`fig_e5_ablation.png`。

---

## 8. E6 真实后端端到端（Ollama qwen3:1.7b）

配置：`policy: mlfq`、`use_context_manager: true`、`base_quantum: 2.0`、准入名额 3；演示 prompt 带 qwen3 的 `/no_think` 软开关（关思考模式，见 8.2）。存档：`results_e6/verify_kernel.txt`、`results_e6/demo_output.json.txt`（含长请求全文）。

### 8.1 结果

`verify_kernel.py all --agents 3`：**PASS**。3 个并发真实请求全部 HTTP 200、返回 `AIOS OK`；`waiting_times` / `turnaround_times` **非空**（每请求 2 条记录 = 1 次时间片中断 + 1 次续跑），上游空列表缺陷修复得到真实后端证实。

`e6_demo.py --long-tokens 300 --short-agents 2`：**DEMO PASS**。

| 请求 | 耗时 | 切片/重提交次数 | 结果 |
|---|---|---|---|
| agent_chat_0（短） | 3.70s | 1 | `AIOS OK` |
| agent_chat_1（短） | 2.69s | 1 | `AIOS OK` |
| agent_batch（300 token 文章） | 20.28s | 6 | 1891 字符完整文章 |

长请求全文首尾连贯（开头 "CPU scheduling is a critical component of operating systems…"，结尾 "…effective scheduling requires careful trade-offs between speed, fairness, and resource utilization to optimize system performance."），证明**中断-恢复闭环在真实后端成立**；短请求先于长请求完成，证明 MLFQ + 准入在真实负载下保交互。

### 8.2 踩坑记录（诚实声明）

1. **思考模式**：qwen3 默认 thinking 使首片长达数十秒、且续写易重复拼接（实测出现过 `AIOS OKAIAIOS OKAI` 式残片）。演示 prompt 加 `/no_think` 后切片语义才清晰。这是模型行为，不是调度缺陷。
2. **Windows 细切片崩溃**：`base_quantum: 0.5` 时长请求被切 44–66 片，Ollama 的 llama-server 子进程在频繁流中断后出现端口复用冲突（`WinError 10054` / "Only one usage of each socket address"）并崩溃，长请求中途死亡。改 `base_quantum: 2.0`（6–7 片）后稳定复现 PASS。**这是环境/后端实现局限**，已写入 §10。
3. **恢复是文本级**：每次重提交重新 prefill（Ollama 日志 `cached n_tokens≈427` 显示前缀缓存命中，但续写指令与增量生成仍真实消耗算力），不是 KV-cache 快照续跑。

---

## 9. 上游缺陷清单与修复（复用 / 自建 / 验证三段式）

**复用**：AIOS 内核骨架（4 条全局 syscall 队列、BaseScheduler ABC、`*_nonblock` 工厂、runtime 策略选择）、FIFO 调度器、LiteLLM/Ollama 适配层。上游 `fifo_scheduler.py`、`rr_scheduler.py` 原文件**一行未动**。

**自建**：`mlfq_scheduler.py`（v2 异步派发 + 抢占 + 准入）、`admission.py`、`metrics.py`、`rr_scheduler_fixed.py`、MockLLM v2、实验脚本 E2–E6 与出图。

**验证并修复的上游缺陷**（全部有实测证据）：

| # | 缺陷 | 位置 | 修复 |
|---|---|---|---|
| 1 | RR 调度器把单个 syscall 传给期望列表的函数，`TypeError`，实测 0/8 完成 | `rr_scheduler.py:181` | 不改原文件，另建 `rr_scheduler_fixed.py`（8/8 完成） |
| 2 | W/T/开始/结束四个列表恒为 `[]`：`if done: break` 在 append 之前 | `syscall.py` `_execute_syscall` | append 提前到 break 之前；E6 实测列表非空 |
| 3 | 恢复链路断裂：每次重试 pid+1，`context_dict[pid]` 永远对不上 | `syscall.py` | pid 自增移出重试循环，跨重提交稳定 |
| 4 | LiteLLM 路径只存不取：保存了部分文本却从不 `load_context` | `simple_context.py` | 恢复闭环：回填 assistant 续写 + 累积增量 |
| 5 | 调用两个不存在的方法（一调用就 AttributeError） | `simple_context.py` | 改为实际存在的 `get_streaming_completion_response` / `process_completion_streaming_response` |
| 6 | 流式恢复把用户 prompt 当初始累加器，答案前面永远粘着问题 | `simple_context.py` | 初始累加器置空 |
| 7 | 不带 encoding 读 YAML，中文注释在 GBK 环境直接崩 | `config_manager.py` | 显式 `utf-8` |
| 8 | 上下文管理路径传 `api_base`，但 `SimpleContextManager` 签名没有该参数，首次推理即 TypeError | `adapter.py:844` → `simple_context.py` | 补 `api_base` 可选参数并透传 litellm |
| 9 | 错误处理引用 `litellm.exceptions.NotFound`（litellm 1.108.4 不存在，正确名 `NotFoundError`），AttributeError 掩盖原始错误 | `adapter.py:420` | 改为 `NotFoundError` |
| 10 | 内核日志 emoji 在 GBK 控制台 print 崩溃，吞掉真实初始化错误 | Windows 控制台 + `launch.py` | `start-kernel.bat` 设 `PYTHONIOENCODING=utf-8` |

---

## 10. 局限（诚实声明）

1. **文本级恢复，不是 KV-cache 快照**：LiteLLM/Ollama 路径的中断恢复靠「assistant 回填 + 续写指令」，恢复后模型重新 prefill，语义连续但计算不连续；HF 本地路径虽保存 `past_key_values`，上游 forward 并未真正复用（每步重算全序列），本项目未改动该行为。
2. **切换成本是参数化模拟**：E4 的 save/restore 成本来自 Mock 参数（0–0.2s 扫描），不是真实硬件测量；真实后端的切换开销受 Ollama 流式粒度限制，E6 只做定性验证。
3. **准入拒绝采用非阻塞重试**：被拒请求重新入队下轮再试，高负载下重试计数很大（E5 的 denied_* 是重试次数）；未实现「拒绝即失败返回」的语义。
4. **W 的口径是首次派发前等待**：被抢占后重新排队的等待计入周转 T，不重复计入 W。
5. **RR_fixed 对照组 max_batch=1 时吞吐与名额无关**：这是轮转实现的派发语义，解读 E5 时需注意。
6. 模拟实验的绝对秒数依赖机器负载，跨机器比较请只比相对关系；所有实验固定 seed=7、重复 3–5 次，CSV 内含标准差列。
7. **Windows + Ollama 的细切片局限**：quantum 0.5s 下长请求 44–66 次流中断会触发 llama-server 端口复用崩溃（E6 实测）；真实后端演示请用 quantum ≥2s。思考型模型（qwen3 默认 thinking）需 `/no_think` 才能得到干净的切片-续写语义。

---

## 11. 复现命令

```powershell
.\venv\Scripts\python.exe experiments\verify_schedulers.py          # E1
.\venv\Scripts\python.exe experiments\run_experiments.py `
    --scenario poisson --profile typed --n 48 --agents 6 `
    --rate 20 --max-concurrency 1 --base-quantum 0.2 --boost-interval 2 `
    --rr-max-batch 1 --time-slice 0.5 --save-cost 0.01 --restore-cost 0.01 `
    --repeats 5 --out experiments\results_e2                        # E2
.\venv\Scripts\python.exe experiments\run_e3.py --repeats 3         # E3
.\venv\Scripts\python.exe experiments\run_e4.py --repeats 3         # E4
.\venv\Scripts\python.exe experiments\run_e5.py --repeats 3         # E5
.\venv\Scripts\python.exe experiments\plot_results.py               # 出图
# E6：见 README §8.5（起 Ollama + 内核后跑 verify_kernel.py / e6_demo.py）
```

v1 批派发历史数据（`results/`、`results_serial/`）可用 `--sync-dispatch` 复现，仅作批屏障局限的对照，不作主结论。
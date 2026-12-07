"""MLFQ（多级反馈队列）调度器 —— AIOS syscall 层实现（v2）。

设计要点
--------
把操作系统课里的 MLFQ 搬到 AIOS 的 LLM syscall 调度层。被调度的对象是
Agent 发出的 LLM 请求，等级记账单位是 **Agent**（对应 OS 的进程）：同一个
Agent 的所有请求共享它的当前队列等级；时间片与升降级判定按**单个请求**计。

五条规则（与教材一致）：
  R1  高优先级队列非空时，绝不去跑低优先级队列；同级内部 FIFO。
  R2  新 Agent 一律进入最高优先级 Q0。
  R3  请求用完整个时间片仍未完成 → 该 Agent 降一级；时间片内很快完成
      （短任务）→ 保持或提升一级。
  R4  每隔 ``boost_interval`` 秒把所有等待中的请求提回 Q0（老化，防饥饿）。
  R5  高层出现新任务且并发名额已满时，**抢占**正在执行的低层任务
      （置 ``preempt_requested``，后端在分片边界中断并保存上下文），
      被抢占者按 R3 降级回队。

v2 相对 v1 的增量（W3，对应助教反馈的三个问题）
-----------------------------------------------
1. **异步派发**（``async_dispatch=True``，默认）：每个请求独立线程执行，
   调度循环不等整批回来 —— 消除 v1 的「批屏障」，并发名额由准入控制；
2. **单请求时间片 + 真抢占**：``set_time_limit(quantum[level])`` 逐请求
   生效，后端（MockLLM / SimpleContextManager）超时中断返回 unfinished，
   调度器保存现场、降级、回队续跑；
3. **准入接进内核**：``ResourceAdmission``（并发名额 + 每 Agent Token
   预算）在派发点生效，超额请求回队等待，不阻塞合规请求。

``async_dispatch=False`` 时完整保留 v1 的整批同步路径，用于复现
``results_serial/`` 等历史数据（接口与行为均不变）。

与已有工作的区分
----------------
- 上游 issue #554 那组做的是**静态优先级 + 加权公平份额**，明确放弃了 MLFQ。
- AgentRM 用的是 MLFQ + 限流准入，但不在 AIOS 内核里。
- 本实现只做「AIOS syscall 层的 MLFQ」，不做静态优先级，不声称算法原创。

STATUS: v1 冻结的构造参数与方法签名全部保留；v2 只**追加**可选参数。
组员可在 ``_select_level`` / ``_account`` / ``_maybe_boost`` 三个钩子里
替换策略，不要改动公开签名。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

from .fifo_scheduler import FIFOScheduler
from .admission import ResourceAdmission
from .metrics import MetricsCollector

import logging
import traceback

logger = logging.getLogger(__name__)


class MLFQScheduler(FIFOScheduler):
    """多级反馈队列调度器（仅接管 LLM 队列）。

    Memory / Storage / Tool 三类请求不参与 MLFQ，语义与 FIFO 完全一致
    （直接复用 ``FIFOScheduler`` 的实现），因为它们不是本项目的调度目标。

    Args:
        llm / memory_manager / storage_manager / tool_manager: 组件依赖。
        log_mode: ``console`` 或 ``file``。
        get_llm_syscall / get_memory_syscall / get_storage_syscall / get_tool_syscall:
            四个队列的取数函数。
        levels: 队列级数，默认 3。
        base_quantum: Q0 的时间片（秒），默认 0.5。
        quantum_ratio: 每降一级时间片放大倍数，默认 2.0（0.5 / 1.0 / 2.0）。
        boost_interval: 老化提升周期（秒），默认 5.0；<=0 表示关闭。
        max_batch: 批模式一轮最多派发多少请求；异步模式未设并发名额时
            兼作在飞上限，默认 4。
        poll_interval: 队列全空时的轮询间隔（秒），默认 0.01。
        enable_aging: 是否启用 R4 老化，默认 True。
        demote_ratio: 执行耗时 / 时间片 >= 该值判定「用满」（批模式），默认 0.9。
        promote_ratio: 执行耗时 / 时间片 <= 该值判定「短任务」，默认 0.25。
        async_dispatch: v2 异步派发（默认 True）；False 回到 v1 整批同步。
        preemptive: 是否启用 R5 抢占（仅异步模式），默认 True。
        enable_admission: 是否启用准入控制，默认 True（消融组置 False）。
        max_llm_concurrency: LLM 并发名额（「核数」）；None 时异步模式
            用 max_batch 兜底，避免线程爆炸。
        default_token_budget: 每 Agent Token 预算；None 表示不启用预算。
        metrics_output: 指标 JSONL 落盘路径；None 表示只留内存。
    """

    def __init__(
        self,
        llm: Any,
        memory_manager: Any,
        storage_manager: Any,
        tool_manager: Any,
        log_mode: str,
        get_llm_syscall: Any,
        get_memory_syscall: Any,
        get_storage_syscall: Any,
        get_tool_syscall: Any,
        levels: int = 3,
        base_quantum: float = 0.5,
        quantum_ratio: float = 2.0,
        boost_interval: float = 5.0,
        max_batch: int = 4,
        poll_interval: float = 0.01,
        enable_aging: bool = True,
        demote_ratio: float = 0.9,
        promote_ratio: float = 0.25,
        batch_interval: float = 1.0,
        async_dispatch: bool = True,
        preemptive: bool = True,
        enable_admission: bool = True,
        max_llm_concurrency: Optional[int] = None,
        default_token_budget: Optional[int] = None,
        metrics_output: Optional[str] = None,
    ) -> None:
        super().__init__(
            llm,
            memory_manager,
            storage_manager,
            tool_manager,
            log_mode,
            get_llm_syscall,
            get_memory_syscall,
            get_storage_syscall,
            get_tool_syscall,
            batch_interval=batch_interval,
        )

        self.levels = max(1, int(levels))
        self.base_quantum = max(0.01, float(base_quantum))
        self.quantum_ratio = max(1.0, float(quantum_ratio))
        self.quantums: List[float] = [
            self.base_quantum * (self.quantum_ratio ** i)
            for i in range(self.levels)
        ]

        self.boost_interval = float(boost_interval)
        self.enable_aging = bool(enable_aging) and self.boost_interval > 0
        self.max_batch = max(1, int(max_batch))
        self.poll_interval = max(0.001, float(poll_interval))
        self.demote_ratio = float(demote_ratio)
        self.promote_ratio = float(promote_ratio)

        # ---- v2 新增 ----
        self.async_dispatch = bool(async_dispatch)
        self.preemptive = bool(preemptive)
        self.enable_admission = bool(enable_admission)
        if self.async_dispatch and self.enable_admission:
            concurrency = (
                int(max_llm_concurrency)
                if max_llm_concurrency
                else self.max_batch
            )
        else:
            concurrency = None
        self.admission = ResourceAdmission(
            max_llm_concurrency=concurrency,
            default_token_budget=default_token_budget,
        )
        self.metrics = MetricsCollector(output=metrics_output)
        # 在飞请求：id(syscall) -> (level, syscall)
        self._inflight: Dict[int, Tuple[int, Any]] = {}
        self._inflight_lock = threading.Lock()

        # 每个等级一个等待队列；索引 0 是最高优先级
        self._ready: List[Deque[Any]] = [deque() for _ in range(self.levels)]
        # Agent -> 当前等级（Agent 即 OS 里的「进程」）
        self._agent_level: Dict[str, int] = {}
        self._last_boost = time.time()

        self.stats: Dict[str, Any] = {
            "policy": "mlfq",
            "admitted": 0,
            "dispatched": 0,
            "demotions": 0,
            "promotions": 0,
            "boosts": 0,
            "batches": 0,
            "by_level": [0] * self.levels,
            "max_queue_depth": 0,
            "preemptions": 0,
            "requeues": 0,
            "max_inflight": 0,
        }

    # ------------------------------------------------------------------
    # 公共查询接口（冻结）
    # ------------------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        """返回调度器状态快照，供实验脚本与可视化采集。"""
        snapshot = dict(self.stats)
        snapshot.update(
            {
                "levels": self.levels,
                "quantums": list(self.quantums),
                "queue_depth": [len(q) for q in self._ready],
                "agent_levels": dict(self._agent_level),
                "enable_aging": self.enable_aging,
                "async_dispatch": self.async_dispatch,
                "preemptive": self.preemptive,
                "enable_admission": self.enable_admission,
                "denied_concurrency": self.admission.denied_concurrency,
                "denied_budget": self.admission.denied_budget,
                "metrics": self.metrics.summary(),
                "ledger": self.admission.ledger.snapshot(),
            }
        )
        return snapshot

    def level_of(self, agent_name: str) -> int:
        """返回某个 Agent 当前所在的队列等级（未出现过则为 0）。"""
        return self._agent_level.get(agent_name, 0)

    # ------------------------------------------------------------------
    # R2：准入
    # ------------------------------------------------------------------
    def _admit(self, syscall: Any) -> None:
        """新请求进入其 Agent 当前等级对应的队列；首次出现默认 Q0。"""
        agent = getattr(syscall, "agent_name", None) or "unknown"
        level = self._agent_level.get(agent, 0)
        syscall.queue_level = level
        syscall.waited_since = time.time()
        self._ready[level].append(syscall)
        self.stats["admitted"] += 1
        depth = sum(len(q) for q in self._ready)
        if depth > self.stats["max_queue_depth"]:
            self.stats["max_queue_depth"] = depth

    def _ingest(self) -> None:
        """把全局 LLM 队列里的请求全部搬进分级队列（非阻塞）。"""
        from queue import Empty

        while True:
            try:
                syscall = self.get_llm_syscall()
            except Empty:
                break
            if syscall is None:
                continue
            self._admit(syscall)

    # ------------------------------------------------------------------
    # R1：选最高优先级非空队列
    # ------------------------------------------------------------------
    def _select_level(self) -> Optional[int]:
        for level in range(self.levels):
            if self._ready[level]:
                return level
        return None

    def _take(self, level: int) -> List[Any]:
        queue = self._ready[level]
        batch: List[Any] = []
        while queue and len(batch) < self.max_batch:
            batch.append(queue.popleft())
        return batch

    # ------------------------------------------------------------------
    # R4：老化提升
    # ------------------------------------------------------------------
    def _maybe_boost(self) -> None:
        if not self.enable_aging:
            return
        now = time.time()
        if now - self._last_boost < self.boost_interval:
            return

        pending: List[Any] = []
        for level in range(self.levels):
            queue = self._ready[level]
            while queue:
                pending.append(queue.popleft())
        for syscall in pending:
            syscall.queue_level = 0
            self._ready[0].append(syscall)

        for agent in self._agent_level:
            self._agent_level[agent] = 0

        self._last_boost = now
        self.stats["boosts"] += 1
        if pending:
            self.logger.log(
                f"MLFQ aging boost: {len(pending)} pending request(s) promoted to Q0.\n",
                "info",
            )

    # ------------------------------------------------------------------
    # R3：等级升降（批模式，v1 冻结行为）
    # ------------------------------------------------------------------
    def _account(self, batch: List[Any], level: int, elapsed: float) -> None:
        """按本批耗时调整参与 Agent 的等级。"""
        quantum = self.quantums[level]
        agents = {getattr(sc, "agent_name", None) or "unknown" for sc in batch}

        if elapsed >= quantum * self.demote_ratio and level < self.levels - 1:
            for agent in agents:
                self._agent_level[agent] = level + 1
            self.stats["demotions"] += len(agents)
            return

        if elapsed <= quantum * self.promote_ratio and level > 0:
            for agent in agents:
                self._agent_level[agent] = level - 1
            self.stats["promotions"] += len(agents)
            return

        for agent in agents:
            self._agent_level.setdefault(agent, level)

    # ------------------------------------------------------------------
    # v1 批模式执行（冻结，用于复现历史数据）
    # ------------------------------------------------------------------
    def _dispatch(self, batch: List[Any], level: int) -> None:
        """执行一批请求，异常也要保证收尾（否则调用方永久阻塞）。"""
        quantum = self.quantums[level]
        window_start = time.time()

        prepared: List[Any] = []
        for syscall in batch:
            try:
                syscall.set_status("executing")
                syscall.set_time_limit(quantum)
                syscall.set_start_time(window_start)
                setattr(syscall, "mlfq_level", level)
                prepared.append(syscall)
            except Exception as exc:  # pragma: no cover
                logger.error("MLFQ prepare failed: %s", exc)

        if not prepared:
            return

        try:
            self.logger.log(
                f"MLFQ Q{level} dispatching {len(prepared)} LLM syscall(s), "
                f"quantum={quantum:.2f}s.\n",
                "executing",
            )
            self.llm.execute_llm_syscalls(prepared)
        except Exception as exc:
            logger.error("MLFQ batch execution failed: %s", exc)
            traceback.print_exc()
        finally:
            now = time.time()
            for syscall in prepared:
                try:
                    if syscall.get_end_time() is None:
                        syscall.set_end_time(now)
                    if syscall.get_status() != "done":
                        syscall.set_status("done")
                    syscall.event.set()
                except Exception:
                    pass

        # 用「实际服务时间」而不是墙钟窗口判定是否用满时间片。
        services = []
        for syscall in prepared:
            start = syscall.get_start_time()
            end = syscall.get_end_time()
            if start is not None and end is not None and end >= start:
                services.append(end - start)
        elapsed = max(services) if services else (now - window_start)

        self.stats["dispatched"] += len(prepared)
        self.stats["batches"] += 1
        self.stats["by_level"][level] += len(prepared)
        self._account(prepared, level, elapsed)

    def _process_batch_mode(self) -> None:
        """v1 主循环：准入 → 老化 → 选级 → 整批派发。"""
        while self.active:
            self._ingest()
            self._maybe_boost()

            level = self._select_level()
            if level is None:
                time.sleep(self.poll_interval)
                continue

            batch = self._take(level)
            if not batch:
                continue
            self._dispatch(batch, level)

    # ------------------------------------------------------------------
    # v2 异步模式
    # ------------------------------------------------------------------
    def _dispatch_ready(self) -> int:
        """把能准入的请求逐个派发（不等待执行），超额的回队。"""
        denied: List[Tuple[int, Any]] = []
        dispatched = 0
        while True:
            level = self._select_level()
            if level is None:
                break
            syscall = self._ready[level].popleft()
            if self.admission.allow(syscall):
                self._launch(syscall, level)
                dispatched += 1
            else:
                # FR4：超额请求回队等待，不阻塞其他合规请求
                denied.append((level, syscall))
        for level, syscall in denied:
            self._ready[level].append(syscall)
        return dispatched

    def _launch(self, syscall: Any, level: int) -> None:
        syscall.mlfq_level = level
        syscall.mlfq_dispatches = getattr(syscall, "mlfq_dispatches", 0) + 1
        syscall.was_preempted = False
        syscall.set_status("executing")
        syscall.set_time_limit(self.quantums[level])
        syscall._last_dispatch_at = time.time()
        if syscall.get_start_time() is None:
            syscall.set_start_time(time.time())
        with self._inflight_lock:
            self._inflight[id(syscall)] = (level, syscall)
            n = len(self._inflight)
        if n > self.stats["max_inflight"]:
            self.stats["max_inflight"] = n
        self.stats["dispatched"] += 1
        self.stats["by_level"][level] += 1
        worker = threading.Thread(
            target=self._run_one,
            args=(syscall, level),
            daemon=True,
            name=f"mlfq-exec-{getattr(syscall, 'agent_name', '?')}",
        )
        worker.start()

    def _run_one(self, syscall: Any, level: int) -> None:
        """单请求执行 + 完成点处理（在独立线程里，不阻塞调度循环）。"""
        try:
            self.llm.execute_llm_syscalls([syscall])
        except Exception as exc:
            logger.error("MLFQ async execution failed: %s", exc)
            traceback.print_exc()

        response = syscall.get_response()
        finished = response is None or getattr(response, "finished", True)
        restore_time = getattr(syscall, "mock_last_restore_time", 0.0)

        with self._inflight_lock:
            self._inflight.pop(id(syscall), None)
        self.admission.release(syscall, response)

        agent = getattr(syscall, "agent_name", None) or "unknown"
        now = time.time()

        if finished:
            if syscall.get_end_time() is None:
                syscall.set_end_time(now)
            if syscall.get_status() != "done":
                syscall.set_status("done")
            syscall.event.set()
            # R3b：本级时间片内很快完成 → 短任务，提级
            slice_used = now - getattr(syscall, "_last_dispatch_at", now)
            if (
                level > 0
                and slice_used <= self.quantums[level] * self.promote_ratio
            ):
                self._agent_level[agent] = level - 1
                self.stats["promotions"] += 1
            else:
                self._agent_level.setdefault(agent, level)
            self.metrics.record_completion(
                syscall, level, "mlfq", extra={"restore_time": restore_time}
            )
            return

        # ---- 未完成：时间片用尽或被抢占 → 保存现场、降级、回队续跑 ----
        reason = (
            "preempted" if getattr(syscall, "was_preempted", False)
            else "quantum_expired"
        )
        new_level = min(level + 1, self.levels - 1)  # R3a（被抢占者同规则）
        self._agent_level[agent] = new_level
        syscall.queue_level = new_level
        syscall.waited_since = now
        self.stats["demotions"] += 1
        self.metrics.record_switch(
            syscall,
            reason,
            level,
            new_level,
            save_time=getattr(syscall, "mock_last_save_time", 0.0),
            restore_time=restore_time,
            policy="mlfq",
        )
        if not syscall.event.is_set():
            # Mock 契约：后端不收尾，调度器负责把同一对象回队续跑。
            self.stats["requeues"] += 1
            self._ready[new_level].append(syscall)
        # 真实 adapter 已 event.set() 通知执行器：SyscallExecutor 会用
        # **同一 pid** 重新提交后续 syscall（syscall.py 的修复），新请求
        # 经 _admit 进入该 Agent 已降级的队列，上下文按 pid 恢复。
        # 这里不能再回队旧对象，否则会重复执行。

    def _maybe_preempt(self) -> None:
        """R5：名额已满且有更高层请求等待时，抢占在飞的低层任务。"""
        if not self.preemptive:
            return
        cap = self.admission.max_llm_concurrency
        if cap is None:
            return  # 名额无限时等待者会被直接派发，无需抢占
        with self._inflight_lock:
            if len(self._inflight) < cap:
                return
            waiting_level = self._select_level()
            if waiting_level is None:
                return
            for level, syscall in list(self._inflight.values()):
                if level > waiting_level and not getattr(
                    syscall, "preempt_requested", False
                ):
                    syscall.preempt_requested = True
                    syscall.was_preempted = True
                    self.stats["preemptions"] += 1

    def _process_async_mode(self) -> None:
        """v2 主循环：准入 → 老化 → 抢占 → 异步派发，不等整批回来。"""
        while self.active:
            self._ingest()
            self._maybe_boost()
            self._maybe_preempt()
            dispatched = self._dispatch_ready()
            if not dispatched:
                time.sleep(self.poll_interval)

    # ------------------------------------------------------------------
    # 主循环入口
    # ------------------------------------------------------------------
    def process_llm_requests(self) -> None:
        if self.async_dispatch:
            self._process_async_mode()
        else:
            self._process_batch_mode()

    def stop(self) -> None:
        super().stop()
        self.metrics.close()


__all__ = ["MLFQScheduler"]
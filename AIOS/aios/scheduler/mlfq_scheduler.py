"""MLFQ（多级反馈队列）调度器 —— AIOS syscall 层实现。

设计要点
--------
把操作系统课里的 MLFQ 搬到 AIOS 的 LLM syscall 调度层。被调度的对象是
Agent 发出的 LLM 请求，调度单位是 **Agent**（对应 OS 的进程），而不是单条
请求：同一个 Agent 的所有请求共享它的当前队列等级。

五条规则（与教材一致）：
  R1  高优先级队列非空时，绝不去跑低优先级队列；同级内部 FIFO。
  R2  新 Agent 一律进入最高优先级 Q0。
  R3  一个 Agent 用完整个时间片仍未完成 → 降一级；很快让出（短任务）→ 保持
      或提升一级。
  R4  每隔 ``boost_interval`` 秒把所有等待中的请求提回 Q0（老化，防饥饿）。
  R5  队列级数 ``levels``、基础时间片 ``base_quantum``、倍率 ``quantum_ratio``
      全部可配，时间片随级别递增（越往下给得越多，长任务少被打断）。

与已有工作的区分
----------------
- 上游 issue #554 那组做的是**静态优先级 + 加权公平份额**，明确放弃了 MLFQ。
- AgentRM 用的是 MLFQ + 限流准入，但不在 AIOS 内核里。
- 本实现只做「AIOS syscall 层的 MLFQ」，不做静态优先级，不声称算法原创。

STATUS: 接口已冻结（构造参数与方法签名不再变动）。组员可在
``_select_level`` / ``_account`` / ``_maybe_boost`` 三个钩子里替换策略，
不要改动公开签名。

已知近似（v1，须在报告中如实说明）
----------------------------------
1. 时间片按「整批执行窗口」计量，不是 per-request 精确计时；
2. 不在执行中途抢占（云端 API 无法安全中断），只在下一次派发时体现等级变化；
3. 因此本实现衡量的是「调度顺序带来的响应时间差异」，不是「中断粒度」。
"""

from __future__ import annotations

import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional

from .fifo_scheduler import FIFOScheduler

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
        max_batch: 一轮最多派发多少请求，默认 4。
        poll_interval: 队列全空时的轮询间隔（秒），默认 0.01。
        enable_aging: 是否启用 R4 老化，默认 True。
        demote_ratio: 执行耗时 / 时间片 >= 该值判定「用满」，默认 0.9。
        promote_ratio: 执行耗时 / 时间片 <= 该值判定「短任务」，默认 0.25。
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
    # R3：等级升降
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
    # 执行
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
                # 打点：本请求被分配到哪一级，供事后分析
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
        # 有并发上限时，墙钟窗口包含排队等名额的时间，用它会让所有批次
        # 都被误判为「用满」并连锁降级。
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

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    def process_llm_requests(self) -> None:
        """MLFQ 主循环：准入 → 老化 → 选级 → 派发。"""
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


__all__ = ["MLFQScheduler"]

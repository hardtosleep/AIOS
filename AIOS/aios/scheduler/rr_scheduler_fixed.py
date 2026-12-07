"""RR 对照组（修复版）。

上游 ``aios/scheduler/rr_scheduler.py`` 的 ``process_llm_requests`` 直接把
``get_llm_syscall()`` 返回的**单个** ``LLMSyscall`` 传给了
``_execute_batch_syscalls``，而后者第一行就 ``for syscall in batch``，
于是抛 ``TypeError: 'LLMSyscall' object is not iterable``，调度线程当场退出，
所有请求永久挂起（调用方 ``join()`` 阻塞到超时）。

本文件**不修改上游文件**，只新增一个修复版作为实验对照组，便于在报告里
对比「上游缺陷版 vs 修复版」。

与 FIFO 的差异（这才是 RR 该有的语义）：
1. 不等待 ``batch_interval`` 攒批，队列非空就立刻发起一轮；
2. 每个请求执行前 ``set_time_limit(time_slice)``，供上下文管理器判定是否中断；
3. 一轮取多个请求并行执行，而不是一次一个串行；
4. **v2（W3）**：时间片用尽未完成（``response.finished=False``）的请求
   **回队尾轮转续跑**，而不是被强制标记 done —— 配合 ``max_batch=1``
   就是教科书式的单请求时间片 RR。上下文保存/恢复由后端负责
   （MockLLM v2 / SimpleContextManager）。

STATUS: 可用于实验对照。v1 冻结的构造签名不变。
"""

from __future__ import annotations

import time
import traceback
from collections import deque
from queue import Empty
from typing import Any, List, Optional

from .rr_scheduler import RRScheduler

import logging

logger = logging.getLogger(__name__)


class RRSchedulerFixed(RRScheduler):
    """修复后的 RR 调度器。

    Args:
        *args: 透传给 ``RRScheduler`` / ``BaseScheduler``（共 9 个位置参数）。
        time_slice: 单个请求的时间片（秒），写入 ``syscall.time_limit``。
        max_batch: 一轮最多取多少个请求，防止队列长时单轮过重。
        poll_interval: 队列为空时的轮询间隔（秒）。

    Attributes:
        rounds: 已发起的调度轮数。
        batches_executed: 已执行的批次总数。
        dispatches: 已派发的请求总数（用于计算吞吐）。
    """

    def __init__(
        self,
        *args: Any,
        time_slice: float = 1.0,
        max_batch: int = 16,
        poll_interval: float = 0.01,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, time_slice=time_slice, **kwargs)
        self.max_batch = max(1, int(max_batch))
        self.poll_interval = max(0.001, float(poll_interval))

        self.rounds = 0
        self.batches_executed = 0
        self.dispatches = 0
        self.requeues = 0
        # 时间片用尽的请求回这里轮转（RR 的就绪队列）
        self._pending: deque = deque()

    # ------------------------------------------------------------------
    # 队列取数
    # ------------------------------------------------------------------
    def _drain_batch(self) -> List[Any]:
        """非阻塞地取至多 ``max_batch`` 个请求。

        与 FIFO 的 ``while True: get()`` 不同，这里一旦取不到就结束本轮，
        不再额外等待 ``batch_interval``，这就是 RR「按时间片轮转」的入口。
        """
        batch: List[Any] = []
        while len(batch) < self.max_batch:
            try:
                batch.append(self.get_llm_syscall())
            except Empty:
                break
        return [sc for sc in batch if sc is not None]

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    def _execute_batch_syscalls(
        self,
        batch: Any,
        executor: Any,
        syscall_type: str,
    ) -> List[Any]:
        """执行一批请求，返回时间片用尽、需要回队轮转的请求。

        相比上游做了四件事：
        1. 入参容错：单个 syscall 自动包成 list（这就是上游崩溃的根因）；
        2. 完成的请求兜底写 ``end_time`` / ``status=done`` / ``event.set()``，
           任何异常都不会让调用方永久阻塞；
        3. **未完成**（``finished=False``）且后端未收尾的请求不再被强制
           标记 done，而是返回给主循环回队尾续跑（真正的 RR 语义）；
        4. 记录派发计数。
        """
        if batch is None:
            return []
        if not isinstance(batch, (list, tuple)):
            batch = [batch]
        batch = [sc for sc in batch if sc is not None]
        if not batch:
            return []

        window_start = time.time()
        prepared = []
        for syscall in batch:
            try:
                syscall.set_status("executing")
                syscall.set_time_limit(self.time_slice)
                # 只记首次执行时刻，续跑不覆盖（W 统计口径）
                if syscall.get_start_time() is None:
                    syscall.set_start_time(window_start)
                prepared.append(syscall)
            except Exception as exc:  # pragma: no cover - 防御性
                logger.error("RR(fixed) prepare failed: %s", exc)

        if not prepared:
            return []

        try:
            self.logger.log(
                f"RR(fixed) dispatching {len(prepared)} {syscall_type} syscall(s), "
                f"time_slice={self.time_slice}s.\n",
                "executing",
            )
            executor(prepared)
        except Exception as exc:
            logger.error("RR(fixed) batch execution failed: %s", exc)
            traceback.print_exc()
            for syscall in prepared:
                try:
                    syscall.set_status("done")
                    if syscall.get_end_time() is None:
                        syscall.set_end_time(time.time())
                    syscall.event.set()
                except Exception:
                    pass
            self.batches_executed += 1
            self.dispatches += len(prepared)
            return []

        unfinished: List[Any] = []
        now = time.time()
        for syscall in prepared:
            try:
                response = syscall.get_response()
                finished = response is None or getattr(response, "finished", True)
                if not finished:
                    if not syscall.event.is_set():
                        # Mock 契约：后端不收尾，由调度器回队轮转
                        unfinished.append(syscall)
                    # 真实 adapter 已 event.set()：SyscallExecutor 会以
                    # 同一 pid 重新提交，这里不动它，避免重复执行。
                    continue
                if syscall.get_end_time() is None:
                    syscall.set_end_time(now)
                if syscall.get_status() != "done":
                    syscall.set_status("done")
                syscall.event.set()
            except Exception:
                pass

        self.batches_executed += 1
        self.dispatches += len(prepared)
        return unfinished

    def process_llm_requests(self) -> None:
        """RR 主循环：全局队列 → 就绪队列 → 取一轮 → 执行 → 未完成回队尾。"""
        while self.active:
            while True:
                try:
                    syscall = self.get_llm_syscall()
                except Empty:
                    break
                if syscall is not None:
                    self._pending.append(syscall)

            if not self._pending:
                time.sleep(self.poll_interval)
                continue

            batch: List[Any] = []
            while self._pending and len(batch) < self.max_batch:
                batch.append(self._pending.popleft())

            self.rounds += 1
            unfinished = self._execute_batch_syscalls(
                batch, self.llm.execute_llm_syscalls, "LLM"
            )
            for syscall in unfinished:
                self._pending.append(syscall)
            self.requeues += len(unfinished)

    # ------------------------------------------------------------------
    # 观测
    # ------------------------------------------------------------------
    def snapshot(self) -> dict:
        """返回调度器运行计数，供实验脚本采集。"""
        return {
            "policy": "rr_fixed",
            "rounds": self.rounds,
            "batches_executed": self.batches_executed,
            "dispatches": self.dispatches,
            "requeues": self.requeues,
            "time_slice": self.time_slice,
            "max_batch": self.max_batch,
        }


__all__ = ["RRSchedulerFixed"]

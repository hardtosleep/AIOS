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
3. 一轮取多个请求并行执行，而不是一次一个串行。

STATUS: 可用于实验对照。接口已冻结，请勿随意改签名。
"""

from __future__ import annotations

import time
import traceback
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
    ) -> None:
        """执行一批请求，并保证每个请求都被收尾。

        相比上游做了三件事：
        1. 入参容错：单个 syscall 自动包成 list（这就是上游崩溃的根因）；
        2. ``finally`` 里兜底写 ``end_time`` / ``status=done`` / ``event.set()``，
           任何异常都不会让调用方永久阻塞；
        3. 记录派发计数。
        """
        if batch is None:
            return
        if not isinstance(batch, (list, tuple)):
            batch = [batch]
        batch = [sc for sc in batch if sc is not None]
        if not batch:
            return

        window_start = time.time()
        prepared = []
        for syscall in batch:
            try:
                syscall.set_status("executing")
                syscall.set_time_limit(self.time_slice)
                syscall.set_start_time(window_start)
                prepared.append(syscall)
            except Exception as exc:  # pragma: no cover - 防御性
                logger.error("RR(fixed) prepare failed: %s", exc)

        if not prepared:
            return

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
                except Exception:
                    pass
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

        self.batches_executed += 1
        self.dispatches += len(prepared)

    def process_llm_requests(self) -> None:
        """RR 主循环：取一轮 → 执行一轮，不在空队列上攒批。"""
        while self.active:
            batch = self._drain_batch()
            if not batch:
                time.sleep(self.poll_interval)
                continue
            self.rounds += 1
            self._execute_batch_syscalls(
                batch, self.llm.execute_llm_syscalls, "LLM"
            )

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
            "time_slice": self.time_slice,
            "max_batch": self.max_batch,
        }


__all__ = ["RRSchedulerFixed"]

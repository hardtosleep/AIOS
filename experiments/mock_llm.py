"""可控模拟大模型后端（MockLLM）。

为什么需要它
------------
真实 LLM 的调用耗时受网络、显存、批大小影响，抖动可达数倍，足以把调度算法
本身的差异淹没。做算法对比必须先把「服务时间」变成可控变量。

用法
----
给请求对象挂两个属性即可：

    syscall.mock_duration = 0.2      # 本次推理耗时（秒）
    syscall.mock_interruptible = True # 预留：是否允许被时间片打断

真实内核里换成 ``backend: ollama`` 时不受影响，本模块只在实验目录使用。
"""

from __future__ import annotations

import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List

try:  # 尽量用真实响应类型，拿不到时降级为简单对象
    from cerebrum.llm.apis import LLMResponse
except Exception:  # pragma: no cover
    LLMResponse = None  # type: ignore


class _FakeResponse:
    """LLMResponse 的极简替代品，只保证字段可读。"""

    def __init__(self, message: str = "mock ok", status_code: int = 200) -> None:
        self.response_message = message
        self.status_code = status_code
        self.error = None
        self.finished = True
        self.tool_calls = []

    def __repr__(self) -> str:  # pragma: no cover
        return f"<FakeResponse {self.status_code}>"


def _make_response(message: str) -> Any:
    if LLMResponse is not None:
        try:
            return LLMResponse(
                response_message=message, finished=True, status_code=200
            )
        except Exception:
            pass
    return _FakeResponse(message)


class MockLLMAdapter:
    """行为上与 ``LLMAdapter`` 的 ``execute_llm_syscalls`` 兼容的模拟后端。

    Args:
        jitter: 服务时间的相对抖动比例（0 表示完全确定）。
        seed: 抖动随机种子，保证可复现。
        switch_overhead: 每次派发的固定额外开销（秒），用于模拟上下文切换成本。
        max_concurrency: 同时执行上限；None 表示不限制。
        verbose: 打印每次执行，调试用。
    """

    def __init__(
        self,
        jitter: float = 0.0,
        seed: int = 1729,
        switch_overhead: float = 0.0,
        max_concurrency: int | None = None,
        record_actual_start: bool = True,
        verbose: bool = False,
    ) -> None:
        self.jitter = max(0.0, float(jitter))
        self.switch_overhead = max(0.0, float(switch_overhead))
        self.max_concurrency = max_concurrency
        # 关键：调度器里的 start_time 是「派发时刻」，不是「真正开始算的时刻」。
        # 有并发上限时两者差很多，不覆盖会把等待时间算小。
        self.record_actual_start = bool(record_actual_start)
        self.verbose = verbose

        self._rng = random.Random(seed)
        self._rng_lock = threading.Lock()
        self._sem = (
            threading.Semaphore(max_concurrency) if max_concurrency else None
        )

        self.calls = 0
        self.executed_duration = 0.0
        self._stats_lock = threading.Lock()

    # ------------------------------------------------------------------
    def _duration_for(self, syscall: Any) -> float:
        base = getattr(syscall, "mock_duration", None)
        if base is None:
            base = 0.1
        base = max(0.0, float(base))
        if self.jitter:
            with self._rng_lock:
                factor = 1.0 + self._rng.uniform(-self.jitter, self.jitter)
            base *= max(0.01, factor)
        return base

    def _run_one(self, syscall: Any) -> None:
        duration = self._duration_for(syscall)
        if self._sem is not None:
            self._sem.acquire()
        # 拿到并发名额的这一刻，才是真正的「开始执行」
        acquired_at = time.time()
        if self.record_actual_start:
            try:
                syscall.set_start_time(acquired_at)
            except Exception:
                pass
        try:
            if self.switch_overhead:
                time.sleep(self.switch_overhead)
            time.sleep(duration)
        finally:
            if self._sem is not None:
                self._sem.release()

        try:
            syscall.set_response(_make_response("mock ok"))
            syscall.set_status("done")
            syscall.set_end_time(time.time())
            syscall.event.set()
        except Exception:
            pass

        with self._stats_lock:
            self.calls += 1
            self.executed_duration += duration
            if self.verbose:
                print(
                    f"[mock] {getattr(syscall, 'agent_name', '?')} "
                    f"done in {duration:.3f}s"
                )

    # ------------------------------------------------------------------
    def execute_llm_syscalls(self, batch: List[Any]) -> None:
        """并行执行一批请求，签名与真实 adapter 一致。"""
        if not batch:
            return
        # 批量执行时先付一次切换开销，贴近真实「一次内核态进出」的成本
        if self.switch_overhead:
            time.sleep(self.switch_overhead)

        workers = len(batch)
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="mock-llm"
        ) as pool:
            list(pool.map(self._run_one, batch))

    def execute_llm_syscall(self, agent_name: str, query: Any) -> Any:
        """单请求接口，兼容只支持单个执行的调用方。"""
        return _make_response("mock ok")

    def snapshot(self) -> Dict[str, Any]:
        return {
            "mock_calls": self.calls,
            "mock_executed_duration": round(self.executed_duration, 3),
            "switch_overhead": self.switch_overhead,
            "max_concurrency": self.max_concurrency,
        }


__all__ = ["MockLLMAdapter"]

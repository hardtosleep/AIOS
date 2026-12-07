"""可控模拟大模型后端（MockLLM）v2 —— 支持时间片中断、抢占、上下文恢复。

为什么需要它
------------
真实 LLM 的调用耗时受网络、显存、批大小影响，抖动可达数倍，足以把调度算法
本身的差异淹没。做算法对比必须先把「服务时间」变成可控变量。

v2 相对 v1 的增量（W3）
-----------------------
1. **单请求时间片**：尊重 ``syscall.time_limit``，按 ``slice_granularity``
   分片执行，时间片用尽即中断，返回 ``finished=False`` 的部分响应；
2. **抢占**：调度器置 ``syscall.preempt_requested=True``，下一个分片边界
   立即中断（模拟高层抢占低层）；
3. **上下文保存/恢复闭环**：中断时保存剩余工作量与已生成文本（付
   ``context_save_cost``），恢复时续跑（付 ``context_restore_cost``），
   两项耗时分别累计 —— 这就是 E4 切换开销实验的数据源；
4. **Token 用量**：按 ``tokens_per_second`` 生成 usage，供准入记账。

用法
----
    syscall.mock_duration = 0.2        # 总服务时间（秒）
    syscall.set_time_limit(0.1)        # 时间片；None 表示不中断
    syscall.preempt_requested = True   # 调度器请求抢占

中断后的请求**不会**被置 done / end_time / event —— 由调度器决定降级回队
还是收尾。真实内核里换成 ``backend: ollama`` 时不受影响，本模块只在实验目录使用。
"""

from __future__ import annotations

import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, Dict, List, Optional


class _MockUsage(SimpleNamespace):
    pass


class _MockResponse:
    """LLMResponse 的极简替代品，字段可读且能挂 usage。"""

    def __init__(
        self,
        message: str = "mock ok",
        finished: bool = True,
        status_code: int = 200,
        usage: Optional[_MockUsage] = None,
    ) -> None:
        self.response_message = message
        self.status_code = status_code
        self.error = None
        self.finished = finished
        self.tool_calls = []
        self.usage = usage

    def __repr__(self) -> str:  # pragma: no cover
        return f"<MockResponse finished={self.finished}>"


def _make_usage(prompt: int, completion: int) -> _MockUsage:
    return _MockUsage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
    )


class MockLLMAdapter:
    """行为上与 ``LLMAdapter.execute_llm_syscalls`` 兼容的模拟后端。

    Args:
        jitter: 服务时间的相对抖动比例（0 表示完全确定）。
        seed: 抖动随机种子，保证可复现。
        switch_overhead: 每批派发的固定额外开销（秒），v1 遗留参数。
        max_concurrency: 同时执行上限；None 表示不限制（由调度器准入控制）。
        record_actual_start: 首次真正执行时覆盖 start_time（只覆盖一次，
            恢复续跑不覆盖，保证 W 统计的是首次执行时刻）。
        tokens_per_second: 生成速度，用于产生 usage 与 Token 记账。
        context_save_cost: 每次中断保存上下文的耗时（秒）—— PCB 保存。
        context_restore_cost: 每次恢复续跑的耗时（秒）—— PCB 恢复。
        slice_granularity: 分片粒度（秒），时间片/抢占检查的最小间隔。
        verbose: 打印每次执行，调试用。
    """

    def __init__(
        self,
        jitter: float = 0.0,
        seed: int = 1729,
        switch_overhead: float = 0.0,
        max_concurrency: Optional[int] = None,
        record_actual_start: bool = True,
        tokens_per_second: float = 40.0,
        context_save_cost: float = 0.0,
        context_restore_cost: float = 0.0,
        slice_granularity: float = 0.005,
        verbose: bool = False,
    ) -> None:
        self.jitter = max(0.0, float(jitter))
        self.switch_overhead = max(0.0, float(switch_overhead))
        self.max_concurrency = max_concurrency
        self.record_actual_start = bool(record_actual_start)
        self.tokens_per_second = max(1.0, float(tokens_per_second))
        self.context_save_cost = max(0.0, float(context_save_cost))
        self.context_restore_cost = max(0.0, float(context_restore_cost))
        self.slice_granularity = max(0.001, float(slice_granularity))
        self.verbose = verbose

        self._rng = random.Random(seed)
        self._rng_lock = threading.Lock()
        self._sem = (
            threading.Semaphore(max_concurrency) if max_concurrency else None
        )

        # 上下文表：key -> {remaining, text, tokens}（模拟 context_dict[pid]）
        self._contexts: Dict[int, Dict[str, Any]] = {}
        self._ctx_lock = threading.Lock()

        self.calls = 0                  # 完成的请求数
        self.executed_duration = 0.0    # 有效计算时间（不含切换开销）
        self.switches = 0               # 中断次数（时间片用尽 + 被抢占）
        self.preemptions = 0            # 其中由抢占触发的次数
        self.resumes = 0                # 恢复续跑次数
        self.total_save_time = 0.0
        self.total_restore_time = 0.0
        self.tokens_generated = 0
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

    @staticmethod
    def _key(syscall: Any) -> int:
        pid = syscall.get_pid()
        return pid if pid is not None else id(syscall)

    def _run_one(self, syscall: Any) -> None:
        key = self._key(syscall)
        if self._sem is not None:
            self._sem.acquire()
        try:
            # 拿到并发名额的这一刻，才是真正的「开始执行」（只记首次）
            if self.record_actual_start and not getattr(
                syscall, "_mock_first_start_done", False
            ):
                try:
                    syscall.set_start_time(time.time())
                    syscall._mock_first_start_done = True
                except Exception:
                    pass

            # ---- 恢复上下文（PCB restore）----
            with self._ctx_lock:
                ctx = self._contexts.pop(key, None)
            restore_time = 0.0
            if ctx is not None:
                restore_time = self.context_restore_cost
                if restore_time:
                    time.sleep(restore_time)
                remaining = ctx["remaining"]
                text = ctx["text"]
                tokens = ctx["tokens"]
                syscall.mock_last_restore_time = restore_time
                with self._stats_lock:
                    self.resumes += 1
                    self.total_restore_time += restore_time
            else:
                remaining = self._duration_for(syscall)
                text = ""
                tokens = 0

            prompt_tokens = 32
            syscall.mock_tokens_per_second = self.tokens_per_second

            # ---- 分片执行，检查时间片与抢占 ----
            time_limit = syscall.get_time_limit()
            slice_start = time.time()
            interrupted = False
            preempted = False
            executed_here = 0.0
            tokens_f = float(tokens)
            while remaining > 1e-9:
                chunk = min(self.slice_granularity, remaining)
                time.sleep(chunk)
                remaining -= chunk
                executed_here += chunk
                tokens_f += chunk * self.tokens_per_second
                new_tokens = int(tokens_f)
                text += "x" * (new_tokens - tokens)
                tokens = new_tokens
                if getattr(syscall, "preempt_requested", False):
                    interrupted = True
                    preempted = True
                    syscall.preempt_requested = False
                    break
                if time_limit is not None and time.time() - slice_start >= time_limit:
                    interrupted = True
                    break

            with self._stats_lock:
                self.executed_duration += executed_here

            if interrupted:
                # ---- 保存上下文（PCB save），不收尾，交给调度器 ----
                save_time = self.context_save_cost
                if save_time:
                    time.sleep(save_time)
                syscall.mock_last_save_time = save_time
                with self._ctx_lock:
                    self._contexts[key] = {
                        "remaining": remaining,
                        "text": text,
                        "tokens": tokens,
                    }
                with self._stats_lock:
                    self.switches += 1
                    self.total_save_time += save_time
                    if preempted:
                        self.preemptions += 1
                syscall.set_response(
                    _MockResponse(
                        message=text,
                        finished=False,
                        usage=_make_usage(prompt_tokens, tokens),
                    )
                )
                try:
                    syscall.set_status("suspending")
                except Exception:
                    pass
                return

            # ---- 完成 ----
            usage = _make_usage(prompt_tokens, tokens)
            syscall.actual_tokens = usage.total_tokens
            syscall.set_response(
                _MockResponse(message=text or "mock ok", finished=True, usage=usage)
            )
            syscall.set_status("done")
            syscall.set_end_time(time.time())
            syscall.event.set()
            with self._stats_lock:
                self.calls += 1
                self.tokens_generated += usage.total_tokens
                if self.verbose:
                    print(
                        f"[mock] {getattr(syscall, 'agent_name', '?')} "
                        f"done ({executed_here:.3f}s this slice)"
                    )
        finally:
            if self._sem is not None:
                self._sem.release()

    # ------------------------------------------------------------------
    def execute_llm_syscalls(self, batch: List[Any]) -> None:
        """并行执行一批请求，签名与真实 adapter 一致。

        中断的请求保持未完成状态（不 set end_time / event），由调度器回队。
        """
        if not batch:
            return
        if self.switch_overhead:
            time.sleep(self.switch_overhead)
        if len(batch) == 1:
            self._run_one(batch[0])
            return
        with ThreadPoolExecutor(
            max_workers=len(batch), thread_name_prefix="mock-llm"
        ) as pool:
            list(pool.map(self._run_one, batch))

    def execute_llm_syscall(self, agent_name: str, query: Any) -> Any:
        """单请求接口，兼容只支持单个执行的调用方。"""
        return _MockResponse("mock ok")

    def snapshot(self) -> Dict[str, Any]:
        with self._stats_lock:
            return {
                "mock_calls": self.calls,
                "mock_executed_duration": round(self.executed_duration, 3),
                "switch_overhead": self.switch_overhead,
                "max_concurrency": self.max_concurrency,
                "mock_switches": self.switches,
                "mock_preemptions": self.preemptions,
                "mock_resumes": self.resumes,
                "mock_save_time": round(self.total_save_time, 4),
                "mock_restore_time": round(self.total_restore_time, 4),
                "mock_switch_cost_total": round(
                    self.total_save_time + self.total_restore_time, 4
                ),
                "mock_tokens_generated": self.tokens_generated,
            }


__all__ = ["MockLLMAdapter"]
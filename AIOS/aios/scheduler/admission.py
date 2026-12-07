"""资源感知准入控制（最小集）—— 设计文档 §7.3 / G3。

只做两件事：
1. **LLM 并发名额**：信号量抽象「CPU 核数」，名额不足的请求回队等待，
   不阻塞其他合规请求，也不强行中断已发出的远程请求；
2. **每 Agent Token 预算与记账**：准入时用估计值判断，执行后按模型接口
   返回的真实用量扣减（PerAgentLedger）。

不做工具/记忆/存储配额，不做复杂限流算法（范围边界 §3.3）。
"""

from __future__ import annotations

import threading
from collections import defaultdict
from typing import Any, Dict, Optional


def estimate_tokens(syscall: Any) -> int:
    """未执行请求的 Token 需求估计：显式 est_tokens 优先，否则按消息长度估。

    估计只用于准入判断，实际扣减以接口返回用量为准（设计约束 §7.3）。
    """
    explicit = getattr(syscall, "est_tokens", None)
    if explicit is not None:
        return max(1, int(explicit))
    duration = getattr(syscall, "mock_duration", None)
    if duration is not None:
        tps = getattr(syscall, "mock_tokens_per_second", 40.0)
        return max(1, int(float(duration) * float(tps)))
    query = getattr(syscall, "query", None)
    messages = getattr(query, "messages", None) or []
    chars = sum(len(str(m.get("content", ""))) for m in messages if isinstance(m, dict))
    return max(1, chars // 4 + 64)


class PerAgentLedger:
    """每 Agent 的用量账本：实际消耗 Token、请求数、服务时长。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.tokens_used: Dict[str, int] = defaultdict(int)
        self.requests_done: Dict[str, int] = defaultdict(int)
        self.service_time: Dict[str, float] = defaultdict(float)

    def record(self, agent: str, tokens: int, service: float) -> None:
        with self._lock:
            self.tokens_used[agent] += max(0, int(tokens))
            self.requests_done[agent] += 1
            self.service_time[agent] += max(0.0, float(service))

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "tokens_used": dict(self.tokens_used),
                "requests_done": dict(self.requests_done),
                "service_time": {k: round(v, 4) for k, v in self.service_time.items()},
            }


class ResourceAdmission:
    """并发名额 + Token 预算的准入点。

    Args:
        max_llm_concurrency: 并发名额（「核数」）。None 表示不限制。
        default_token_budget: 每 Agent 的 Token 预算。None 表示不启用预算。
    """

    def __init__(
        self,
        max_llm_concurrency: Optional[int] = 3,
        default_token_budget: Optional[int] = None,
    ) -> None:
        self.max_llm_concurrency = max_llm_concurrency
        self.default_token_budget = default_token_budget
        self._sem = (
            threading.Semaphore(int(max_llm_concurrency))
            if max_llm_concurrency
            else None
        )
        self._lock = threading.Lock()
        self._budget: Dict[str, int] = {}
        self.ledger = PerAgentLedger()
        self.denied_concurrency = 0
        self.denied_budget = 0

    def _budget_of(self, agent: str) -> Optional[int]:
        if self.default_token_budget is None:
            return None
        with self._lock:
            if agent not in self._budget:
                self._budget[agent] = int(self.default_token_budget)
            return self._budget[agent]

    def allow(self, syscall: Any) -> bool:
        """非阻塞准入：预算不足或名额已满都返回 False，请求回队等待。"""
        agent = getattr(syscall, "agent_name", None) or "unknown"
        budget = self._budget_of(agent)
        if budget is not None and budget < estimate_tokens(syscall):
            self.denied_budget += 1
            return False
        if self._sem is not None and not self._sem.acquire(blocking=False):
            self.denied_concurrency += 1
            return False
        return True

    def release(self, syscall: Any, response: Any = None) -> None:
        """释放名额并按真实用量记账。只应对 allow() 通过的请求调用。"""
        if self._sem is not None:
            self._sem.release()
        agent = getattr(syscall, "agent_name", None) or "unknown"
        tokens = 0
        usage = getattr(response, "usage", None) if response is not None else None
        if usage is not None:
            tokens = int(getattr(usage, "total_tokens", 0) or 0)
        if tokens == 0:
            tokens = int(getattr(syscall, "actual_tokens", 0) or 0)
        if tokens > 0:
            with self._lock:
                if agent in self._budget:
                    self._budget[agent] -= tokens
            start = syscall.get_start_time()
            end = syscall.get_end_time()
            service = (end - start) if (start and end and end >= start) else 0.0
            self.ledger.record(agent, tokens, service)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            budget = dict(self._budget)
        return {
            "max_llm_concurrency": self.max_llm_concurrency,
            "default_token_budget": self.default_token_budget,
            "denied_concurrency": self.denied_concurrency,
            "denied_budget": self.denied_budget,
            "budget_remaining": budget,
            "ledger": self.ledger.snapshot(),
        }


__all__ = ["ResourceAdmission", "PerAgentLedger", "estimate_tokens"]
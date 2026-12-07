"""实验脚手架：把同一份负载分别喂给 FIFO / RR(fixed) / MLFQ。

关键设计
--------
1. **不走内核**：直接实例化调度器，只替换 ``llm`` 为 ``MockLLMAdapter``，
   四个队列用本地 ``queue.Queue``。这样实验本身零外部依赖、秒级可复现。
2. **指标自采**：从 syscall 对象读 created/start/end，不依赖 AIOS 的返回值。
3. **对齐轮询粒度**：FIFO 默认 ``batch_interval=1.0s``，实验里调到 0.05s，
   否则测到的主要是「1 秒一批」而不是调度策略差异。两组数据都可跑。
"""

from __future__ import annotations

import contextlib
import logging
import os
import queue
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

# 必须在 import aios 之前设置：否则 litellm 启程去拉被墙的模型价目表，卡约 2 分钟
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
os.environ.setdefault("NO_PROXY", "localhost,127.0.0.1,::1")
os.environ.setdefault("no_proxy", "localhost,127.0.0.1,::1")

ROOT = Path(__file__).resolve().parent.parent
AIOS_ROOT = ROOT / "AIOS"
if str(AIOS_ROOT) not in sys.path:
    sys.path.insert(0, str(AIOS_ROOT))

from . import metrics as metrics_mod  # noqa: E402
from .mock_llm import MockLLMAdapter  # noqa: E402
from .workload import Task  # noqa: E402

# aios.syscall.llm 与 aios.syscall.syscall 互相导入。先加载 syscall 子模块，
# 让它拿到已定义的 Syscall，再取 LLMSyscall，否则独立调用时抛 ImportError。
import aios.syscall.syscall  # noqa: E402,F401


class _NullManager:
    """memory/storage/tool 的占位实现；实验里这些队列始终为空。"""

    def address_request(self, syscall: Any) -> None:  # pragma: no cover
        return None


@contextlib.contextmanager
def quiet():
    """屏蔽调度器的 console 日志，否则每批请求都会刷一行彩色输出。"""
    try:
        from aios.utils.logger import SchedulerLogger

        original = SchedulerLogger.log

        def _noop(self, content, level):  # noqa: ANN001
            return None

        SchedulerLogger.log = _noop  # type: ignore[assignment]
    except Exception:
        original = None

    previous_level = logging.root.manager.disable
    logging.disable(logging.INFO)
    try:
        yield
    finally:
        logging.disable(previous_level)
        if original is not None:
            SchedulerLogger.log = original  # type: ignore[assignment]


def _make_queues():
    llm_q: "queue.Queue" = queue.Queue()
    mem_q: "queue.Queue" = queue.Queue()
    sto_q: "queue.Queue" = queue.Queue()
    tool_q: "queue.Queue" = queue.Queue()
    return llm_q, mem_q, sto_q, tool_q


def _blocking_getter(q: "queue.Queue", timeout: float = 0.02):
    """带超时的取数：抛 Empty 让调度线程能检查 active 并退出。"""

    def _get():
        return q.get(timeout=timeout)

    return _get


def build_scheduler(policy: str, mock: MockLLMAdapter, queues, cfg: Dict[str, Any]):
    """按策略名实例化真实调度器（LLM 后端换成 mock）。"""
    llm_q, mem_q, sto_q, tool_q = queues

    common = dict(
        llm=mock,
        memory_manager=_NullManager(),
        storage_manager=_NullManager(),
        tool_manager=_NullManager(),
        log_mode="console",
        get_llm_syscall=llm_q.get_nowait,
        get_memory_syscall=_blocking_getter(mem_q),
        get_storage_syscall=_blocking_getter(sto_q),
        get_tool_syscall=_blocking_getter(tool_q),
    )

    policy = policy.lower()
    if policy == "fifo":
        from aios.scheduler.fifo_scheduler import FIFOScheduler

        return FIFOScheduler(
            **common,
            batch_interval=float(cfg.get("batch_interval", 0.05)),
        )

    if policy == "rr":
        from aios.scheduler.rr_scheduler import RRScheduler

        return RRScheduler(**common, time_slice=float(cfg.get("time_slice", 1.0)))

    if policy == "rr_fixed":
        from aios.scheduler.rr_scheduler_fixed import RRSchedulerFixed

        return RRSchedulerFixed(
            **common,
            time_slice=float(cfg.get("time_slice", 1.0)),
            max_batch=int(cfg.get("max_batch", 16)),
            poll_interval=float(cfg.get("poll_interval", 0.01)),
        )

    if policy == "mlfq":
        from aios.scheduler.mlfq_scheduler import MLFQScheduler

        return MLFQScheduler(
            **common,
            levels=int(cfg.get("levels", 3)),
            base_quantum=float(cfg.get("base_quantum", 0.5)),
            quantum_ratio=float(cfg.get("quantum_ratio", 2.0)),
            boost_interval=float(cfg.get("boost_interval", 5.0)),
            max_batch=int(cfg.get("max_batch", 4)),
            poll_interval=float(cfg.get("poll_interval", 0.01)),
            enable_aging=bool(cfg.get("enable_aging", True)),
            demote_ratio=float(cfg.get("demote_ratio", 0.9)),
            promote_ratio=float(cfg.get("promote_ratio", 0.25)),
            async_dispatch=bool(cfg.get("async_dispatch", True)),
            preemptive=bool(cfg.get("preemptive", True)),
            enable_admission=bool(cfg.get("enable_admission", True)),
            max_llm_concurrency=cfg.get("max_llm_concurrency"),
            default_token_budget=cfg.get("default_token_budget"),
            metrics_output=cfg.get("metrics_output"),
        )

    raise ValueError(f"unknown policy: {policy}")


def _submit(task: Task, llm_q: "queue.Queue"):
    from aios.syscall.llm import LLMSyscall
    from cerebrum.llm.apis import LLMQuery

    query = LLMQuery(messages=[{"role": "user", "content": f"[{task.kind}] probe"}])
    syscall = LLMSyscall(task.agent, query)
    syscall.set_created_time(time.time())
    syscall.set_priority(0)
    syscall.mock_duration = task.duration
    syscall.task_kind = task.kind
    llm_q.put(syscall)
    return syscall


def run_policy(
    policy: str,
    tasks: List[Task],
    cfg: Optional[Dict[str, Any]] = None,
    timeout: Optional[float] = None,
    mock_kwargs: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """跑完一种策略，返回汇总指标 + 原始记录。

    Returns:
        {"summary": {...}, "records": [Record], "raw": [...], "wall_time": float}
    """
    cfg = dict(cfg or {})
    queues = _make_queues()
    mock = MockLLMAdapter(**(mock_kwargs or {}))
    scheduler = build_scheduler(policy, mock, queues, cfg)

    total_work = sum(t.duration for t in tasks)
    if timeout is None:
        timeout = total_work * 3 + tasks[-1].arrival + 30 if tasks else 30

    submitted = []
    started_at = time.time()

    with quiet():
        scheduler.start()
        try:
            for task in tasks:
                due = started_at + task.arrival
                delay = due - time.time()
                if delay > 0:
                    time.sleep(delay)
                submitted.append(_submit(task, queues[0]))

            deadline = time.time() + timeout
            while time.time() < deadline:
                if all(sc.get_end_time() is not None for sc in submitted):
                    break
                time.sleep(0.005)

            finished_at = time.time()
        finally:
            scheduler.active = False
            scheduler.stop()

    records = metrics_mod.collect(submitted)
    incomplete = len(submitted) - len(records)
    wall_time = finished_at - started_at

    extra: Dict[str, Any] = {"incomplete": incomplete}
    if hasattr(scheduler, "snapshot"):
        try:
            snap = scheduler.snapshot()
            for key, value in snap.items():
                if key in ("agent_levels", "quantums", "queue_depth"):
                    continue
                if isinstance(value, dict):
                    continue  # metrics / ledger 等嵌套结构不进 CSV
                extra[f"sch_{key}"] = value
        except Exception:
            pass
    extra.update(mock.snapshot())

    summary = metrics_mod.summarize(records, wall_time, policy, extra)
    return {
        "summary": summary,
        "records": records,
        "raw": [r.as_row() for r in records],
        "wall_time": wall_time,
    }


__all__ = ["run_policy", "build_scheduler", "quiet", "ROOT", "AIOS_ROOT"]

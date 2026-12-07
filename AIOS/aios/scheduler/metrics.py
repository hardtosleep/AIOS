"""最小指标采集（设计文档 §7.7 / G4）—— 实验必需基础设施，不计入创新点。

上游 ``syscall.py`` 的 W/T 列表在正常路径下恒为空（``if done: break`` 位于
append 之前，实测 V6），因此本模块在完成点无条件打点：

- 每请求：到达 / 首次执行 / 完成时间 → 等待 W、周转 T；
- 每次上下文切换：save / restore 耗时 → 切换开销 C；
- 热路径只做内存累加，JSONL 由后台线程异步落盘。
"""

from __future__ import annotations

import json
import queue
import threading
import time
from typing import Any, Dict, List, Optional


class MetricsCollector:
    """线程安全的调度指标采集器。

    Args:
        output: JSONL 输出路径；None 表示只留在内存（实验默认）。
    """

    def __init__(self, output: Optional[str] = None) -> None:
        self._lock = threading.Lock()
        self.completions: List[Dict[str, Any]] = []
        self.switches: List[Dict[str, Any]] = []
        self.total_save_time = 0.0
        self.total_restore_time = 0.0
        self._out_q: "queue.Queue[Optional[dict]]" = queue.Queue()
        self._writer: Optional[threading.Thread] = None
        if output:
            self._writer = threading.Thread(
                target=self._write_loop, args=(output,), daemon=True,
                name="metrics-writer",
            )
            self._writer.start()

    def _write_loop(self, path: str) -> None:
        import os

        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            while True:
                item = self._out_q.get()
                if item is None:
                    break
                handle.write(json.dumps(item, ensure_ascii=False) + "\n")
                handle.flush()

    def _emit(self, event: Dict[str, Any]) -> None:
        if self._writer is not None:
            self._out_q.put(event)

    def record_completion(
        self,
        syscall: Any,
        level: int = -1,
        policy: str = "",
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """完成点打点：W = 首次执行 − 到达，T = 完成 − 到达。"""
        created = syscall.get_created_time()
        start = syscall.get_start_time()
        end = syscall.get_end_time()
        now = time.time()
        event = {
            "type": "completion",
            "ts": now,
            "policy": policy,
            "agent": getattr(syscall, "agent_name", "unknown"),
            "kind": getattr(syscall, "task_kind", "unknown"),
            "level": level,
            "created": created,
            "start": start,
            "end": end,
            "wait": max(0.0, start - created) if (start and created) else None,
            "turnaround": max(0.0, end - created) if (end and created) else None,
            "dispatches": getattr(syscall, "mlfq_dispatches", 1),
        }
        if extra:
            event.update(extra)
        with self._lock:
            self.completions.append(event)
        self._emit(event)
        return event

    def record_switch(
        self,
        syscall: Any,
        reason: str,
        from_level: int,
        to_level: int,
        save_time: float = 0.0,
        restore_time: float = 0.0,
        policy: str = "",
    ) -> Dict[str, Any]:
        """切换打点：reason ∈ {quantum_expired, preempted, io_yield}。"""
        event = {
            "type": "switch",
            "ts": time.time(),
            "policy": policy,
            "agent": getattr(syscall, "agent_name", "unknown"),
            "reason": reason,
            "from_level": from_level,
            "to_level": to_level,
            "save_time": save_time,
            "restore_time": restore_time,
        }
        with self._lock:
            self.switches.append(event)
            self.total_save_time += save_time
            self.total_restore_time += restore_time
        self._emit(event)
        return event

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            waits = [c["wait"] for c in self.completions if c["wait"] is not None]
            turns = [c["turnaround"] for c in self.completions if c["turnaround"] is not None]
            n_switch = len(self.switches)
            save_t = self.total_save_time
            restore_t = self.total_restore_time
        return {
            "completed": len(waits),
            "wait_mean": sum(waits) / len(waits) if waits else None,
            "turnaround_mean": sum(turns) / len(turns) if turns else None,
            "switches": n_switch,
            "switch_overhead_total": round(save_t + restore_t, 6),
            "save_time_total": round(save_t, 6),
            "restore_time_total": round(restore_t, 6),
        }

    def close(self) -> None:
        if self._writer is not None:
            self._out_q.put(None)
            self._writer.join(timeout=5)
            self._writer = None


__all__ = ["MetricsCollector"]
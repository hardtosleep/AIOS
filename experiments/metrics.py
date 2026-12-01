"""指标采集与汇总。

数据来源是 ``Syscall`` 对象本身的三个时间戳（created / start / end），
不依赖 AIOS 的返回值——因为 ``syscall.py`` 里那些列表在正常路径下是空的
（``if status == "done": break`` 在 append 之前），这是实测结论。
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, asdict
from typing import Any, Dict, Iterable, List, Optional


@dataclass
class Record:
    """单个请求的观测记录。"""

    agent: str
    kind: str
    level: int
    created: float
    start: float
    end: float

    @property
    def wait(self) -> float:
        return max(0.0, self.start - self.created)

    @property
    def turnaround(self) -> float:
        return max(0.0, self.end - self.created)

    @property
    def service(self) -> float:
        return max(0.0, self.end - self.start)

    def as_row(self) -> dict:
        row = asdict(self)
        row.update(
            {
                "wait": round(self.wait, 4),
                "turnaround": round(self.turnaround, 4),
                "service": round(self.service, 4),
            }
        )
        return row


def collect(syscalls: Iterable[Any]) -> List[Record]:
    """从 syscall 对象抽取记录，缺失时间戳的请求会被跳过并计数。"""
    records: List[Record] = []
    for syscall in syscalls:
        created = syscall.get_created_time()
        start = syscall.get_start_time()
        end = syscall.get_end_time()
        if created is None or start is None or end is None:
            continue
        records.append(
            Record(
                agent=getattr(syscall, "agent_name", "unknown"),
                kind=getattr(syscall, "task_kind", "unknown"),
                level=int(getattr(syscall, "mlfq_level", -1)),
                created=created,
                start=start,
                end=end,
            )
        )
    return records


def percentile(values: List[float], q: float) -> float:
    """线性插值百分位，q 取 0~100。"""
    if not values:
        return float("nan")
    if len(values) == 1:
        return values[0]
    ordered = sorted(values)
    pos = (len(ordered) - 1) * (q / 100.0)
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return ordered[int(pos)]
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def jain_fairness(values: List[float]) -> float:
    """Jain 公平指数：1 表示完全平均，越低越不公平。"""
    if not values:
        return float("nan")
    total = sum(values)
    denom = len(values) * sum(v * v for v in values)
    if denom <= 0:
        return float("nan")
    return (total * total) / denom


def _stats(values: List[float]) -> Dict[str, float]:
    if not values:
        return {
            "mean": float("nan"),
            "p50": float("nan"),
            "p95": float("nan"),
            "p99": float("nan"),
            "max": float("nan"),
        }
    return {
        "mean": statistics.fmean(values),
        "p50": percentile(values, 50),
        "p95": percentile(values, 95),
        "p99": percentile(values, 99),
        "max": max(values),
    }


def summarize(
    records: List[Record],
    wall_time: float,
    policy: str,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """把请求级记录汇总成一行可直接进 CSV 的指标。"""
    if not records:
        empty: Dict[str, Any] = {
            "policy": policy,
            "count": 0,
            "wall_time": round(wall_time, 3),
        }
        if extra:
            empty.update(extra)
        return empty

    waits = [r.wait for r in records]
    turnarounds = [r.turnaround for r in records]
    services = [r.service for r in records]

    per_agent: Dict[str, List[float]] = {}
    for record in records:
        per_agent.setdefault(record.agent, []).append(record.turnaround)
    agent_means = [
        statistics.fmean(v) for v in per_agent.values() if v
    ]

    by_kind: Dict[str, Dict[str, float]] = {}
    for kind in sorted({r.kind for r in records}):
        subset = [r for r in records if r.kind == kind]
        by_kind[kind] = {
            "count": len(subset),
            "wait_mean": round(statistics.fmean([r.wait for r in subset]), 4),
            "turnaround_mean": round(
                statistics.fmean([r.turnaround for r in subset]), 4
            ),
        }

    short_turn = by_kind.get("short", {}).get("turnaround_mean")
    long_turn = by_kind.get("long", {}).get("turnaround_mean")
    skew = (
        round(long_turn / short_turn, 3)
        if short_turn and long_turn and short_turn > 0
        else float("nan")
    )

    wait_stats = _stats(waits)
    turn_stats = _stats(turnarounds)

    summary: Dict[str, Any] = {
        "policy": policy,
        "count": len(records),
        "wall_time": round(wall_time, 3),
        "throughput_rps": round(len(records) / wall_time, 3)
        if wall_time > 0
        else float("nan"),
        "wait_mean": round(wait_stats["mean"], 4),
        "wait_p50": round(wait_stats["p50"], 4),
        "wait_p95": round(wait_stats["p95"], 4),
        "wait_p99": round(wait_stats["p99"], 4),
        "wait_max": round(wait_stats["max"], 4),
        "turnaround_mean": round(turn_stats["mean"], 4),
        "turnaround_p50": round(turn_stats["p50"], 4),
        "turnaround_p95": round(turn_stats["p95"], 4),
        "turnaround_p99": round(turn_stats["p99"], 4),
        "service_mean": round(statistics.fmean(services), 4),
        "jain_fairness": round(jain_fairness(agent_means), 4),
        "long_over_short_turnaround": skew,
        "agents": len(per_agent),
        "by_kind": by_kind,
    }
    if extra:
        summary.update(extra)
    return summary


def format_table(rows: List[Dict[str, Any]]) -> str:
    """把多行汇总渲染成 Markdown 表格。"""
    if not rows:
        return "(no data)\n"

    columns = [
        ("policy", "策略"),
        ("count", "请求数"),
        ("wait_mean", "平均等待"),
        ("wait_p95", "P95 等待"),
        ("turnaround_mean", "平均周转"),
        ("turnaround_p95", "P95 周转"),
        ("throughput_rps", "吞吐 req/s"),
        ("jain_fairness", "公平指数"),
    ]

    header = "| " + " | ".join(label for _, label in columns) + " |"
    divider = "|" + "|".join(["---"] * len(columns)) + "|"
    lines = [header, divider]
    for row in rows:
        cells = []
        for key, _ in columns:
            value = row.get(key, "")
            if isinstance(value, float):
                cells.append(f"{value:.3f}" if value == value else "n/a")
            else:
                cells.append(str(value))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


__all__ = [
    "Record",
    "collect",
    "summarize",
    "format_table",
    "percentile",
    "jain_fairness",
]

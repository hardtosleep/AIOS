"""确定性模拟负载生成。

两组场景，对应报告里要讨论的两种病：

``poisson``  —— 请求按泊松到达，长短混合。检验平均响应时间与公平性。
``burst``    —— 开局同时涌入一批，之后稀疏。检验队头阻塞（convoy effect）。

固定 seed 后完全可复现，同一份负载可重复喂给三种调度器。
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, asdict
from typing import Dict, List

# 每类任务的耗时段（秒）。按实验时长缩放，见 scale_durations()。
KIND_RANGES: Dict[str, tuple] = {
    "short": (0.05, 0.12),   # 一问一答
    "medium": (0.20, 0.35),  # 多轮对话 / 带记忆检索
    "long": (0.50, 0.90),    # 长链推理 / 工具循环
}

DEFAULT_MIX: Dict[str, float] = {"short": 0.6, "medium": 0.25, "long": 0.15}


@dataclass
class Task:
    """一条待提交的 LLM 请求。"""

    agent: str
    arrival: float      # 相对实验开始的到达时间（秒）
    duration: float     # 期望服务时间（秒）
    kind: str           # short / medium / long

    def as_row(self) -> dict:
        return asdict(self)


def _weighted_choice(rng: random.Random, mix: Dict[str, float]) -> str:
    keys = list(mix.keys())
    weights = [mix[k] for k in keys]
    return rng.choices(keys, weights=weights, k=1)[0]


def generate(
    n: int = 48,
    seed: int = 7,
    scenario: str = "poisson",
    arrival_rate: float = 25.0,
    mix: Dict[str, float] | None = None,
    agents: int = 6,
    scale: float = 1.0,
    profile: str = "typed",
) -> List[Task]:
    """生成一份负载。

    Args:
        n: 请求总数。
        seed: 随机种子，决定任务类型、时长与到达时刻。
        scenario: ``poisson`` / ``burst`` / ``uniform``。
        arrival_rate: 泊松到达率（请求/秒），仅在 ``poisson`` 下生效。
        mix: 任务类型比例，默认 60/25/15。
        agents: 参与竞争的 Agent 数量（编号 agent_0 ...）。
        scale: 所有服务时间乘以该系数，用于整体拉长/压缩实验。
        profile: ``typed`` 让不同 Agent 有不同任务画像（交互型只发短请求、
            批处理型只发长请求），这样才能测出 MLFQ「按行为分层」的效果；
            ``mixed`` 则每个 Agent 都混合长短。

    Returns:
        按 ``arrival`` 升序排列的 Task 列表。
    """
    mix = dict(mix or DEFAULT_MIX)
    rng = random.Random(seed)
    agents = max(1, agents)
    n_interactive = max(1, agents // 3)
    n_batch = max(1, agents // 3)
    tasks: List[Task] = []

    arrival = 0.0
    for i in range(n):
        agent_idx = i % agents
        agent = f"agent_{agent_idx}"

        if profile == "typed":
            if agent_idx < n_interactive:
                kind = "short" if rng.random() < 0.85 else _weighted_choice(rng, mix)
            elif agent_idx < n_interactive + n_batch:
                kind = "long" if rng.random() < 0.85 else _weighted_choice(rng, mix)
            else:
                kind = _weighted_choice(rng, mix)
        else:
            kind = _weighted_choice(rng, mix)

        low, high = KIND_RANGES[kind]
        duration = rng.uniform(low, high) * max(0.01, scale)

        if scenario == "poisson":
            arrival += rng.expovariate(max(0.001, arrival_rate))
        elif scenario == "burst":
            # 前 40% 的请求几乎同时到达，之后间隔拉大
            if i < max(1, int(n * 0.4)):
                arrival += rng.uniform(0.0, 0.01)
            else:
                arrival += rng.uniform(0.10, 0.30)
        elif scenario == "uniform":
            arrival += 1.0 / max(0.001, arrival_rate)
        else:
            raise ValueError(f"unknown scenario: {scenario}")

        tasks.append(
            Task(
                agent=agent,
                arrival=round(arrival, 4),
                duration=round(duration, 4),
                kind=kind,
            )
        )

    tasks.sort(key=lambda t: t.arrival)
    return tasks


def describe(tasks: List[Task]) -> dict:
    """负载的统计摘要，写进报告用。"""
    if not tasks:
        return {"count": 0}

    by_kind: Dict[str, int] = {}
    for task in tasks:
        by_kind[task.kind] = by_kind.get(task.kind, 0) + 1

    total_work = sum(t.duration for t in tasks)
    span = tasks[-1].arrival - tasks[0].arrival
    return {
        "count": len(tasks),
        "agents": len({t.agent for t in tasks}),
        "by_kind": by_kind,
        "total_service_time": round(total_work, 3),
        "arrival_span": round(span, 3),
        "offered_load": round(total_work / span, 2) if span > 0 else math.inf,
    }


__all__ = ["Task", "generate", "describe", "KIND_RANGES", "DEFAULT_MIX"]

"""跑三种调度策略的对比实验，输出 CSV 与 Markdown 表。

用法::

    python experiments/run_experiments.py                       # 默认 48 请求 × 3 轮
    python experiments/run_experiments.py --scenario burst -n 40
    python experiments/run_experiments.py --include-broken-rr    # 复现上游 RR 崩溃

输出（默认写到 experiments/results/）：
    summary.csv / summary.md / raw_<policy>.csv / workload.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from experiments import metrics as metrics_mod  # noqa: E402
from experiments.harness import run_policy  # noqa: E402
from experiments.workload import generate, describe  # noqa: E402

DEFAULT_POLICIES = ["fifo", "rr_fixed", "mlfq"]

AGG_KEYS = [
    "wait_mean",
    "wait_p50",
    "wait_p95",
    "wait_p99",
    "wait_max",
    "turnaround_mean",
    "turnaround_p50",
    "turnaround_p95",
    "turnaround_p99",
    "throughput_rps",
    "jain_fairness",
    "long_over_short_turnaround",
    "sch_preemptions",
    "sch_requeues",
    "sch_denied_concurrency",
    "sch_denied_budget",
    "mock_switches",
    "mock_resumes",
    "mock_save_time",
    "mock_restore_time",
    "mock_switch_cost_total",
    "mock_executed_duration",
]


def aggregate(runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """对多轮重复取均值，标准差单独存。"""
    if not runs:
        return {}
    first = runs[0]["summary"]
    out: Dict[str, Any] = {"policy": first.get("policy", "?")}

    for key in AGG_KEYS:
        values = [
            r["summary"].get(key)
            for r in runs
            if isinstance(r["summary"].get(key), (int, float))
            and r["summary"].get(key) == r["summary"].get(key)
        ]
        out[key] = statistics.fmean(values) if values else float("nan")
        out[f"{key}_sd"] = statistics.pstdev(values) if len(values) > 1 else 0.0

    out["count"] = first.get("count", 0)
    out["incomplete"] = first.get("incomplete", 0)
    out["wall_time"] = statistics.fmean(r["wall_time"] for r in runs)
    out["by_kind"] = first.get("by_kind", {})
    # 有效计算占比 = 有效执行时间 / (有效执行时间 + 切换开销 C)
    eff = out.get("mock_executed_duration", float("nan"))
    cost = out.get("mock_switch_cost_total", float("nan"))
    out["effective_compute_ratio"] = (
        round(eff / (eff + cost), 4)
        if eff == eff and cost == cost and (eff + cost) > 0
        else float("nan")
    )
    return out


def write_csv(path: Path, rows: List[Dict[str, Any]], fields: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def ascii_bars(rows: List[Dict[str, Any]], key: str = "wait_p95") -> str:
    """不给依赖也能一眼看出差距的文本条形图。"""
    values = [
        (row["policy"], row.get(key, float("nan")))
        for row in rows
        if isinstance(row.get(key), (int, float))
        and row.get(key) == row.get(key)
    ]
    if not values:
        return ""
    peak = max(v for _, v in values) or 1.0
    lines = [f"{key} 对比（越长越差）:"]
    for policy, value in values:
        width = int(round(40 * value / peak))
        lines.append(f"  {policy:<10} {'█' * max(1, width)} {value:.3f}s")
    return "\n".join(lines)


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AIOS 调度策略对比实验")
    parser.add_argument("--scenario", default="poisson", choices=["poisson", "burst", "uniform"])
    parser.add_argument("--profile", default="typed", choices=["typed", "mixed"])
    parser.add_argument("--max-concurrency", type=int, default=4, help="模拟的 LLM 并发名额上限")
    parser.add_argument("--n", type=int, default=48, help="请求总数")
    parser.add_argument("--repeats", type=int, default=3, help="每种策略重复轮数")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--agents", type=int, default=6)
    parser.add_argument("--rate", type=float, default=25.0, help="泊松到达率 req/s")
    parser.add_argument("--scale", type=float, default=1.0, help="服务时间缩放")
    parser.add_argument(
        "--policies",
        default=",".join(DEFAULT_POLICIES),
        help="逗号分隔，可选 fifo,rr,rr_fixed,mlfq",
    )
    parser.add_argument("--include-broken-rr", action="store_true", help="加入上游缺陷版 RR")
    parser.add_argument("--fifo-batch-interval", type=float, default=0.05)
    parser.add_argument("--time-slice", type=float, default=1.0)
    parser.add_argument("--rr-max-batch", type=int, default=16, help="RR 一轮派发数；1 = 教科书式单请求轮转")
    parser.add_argument("--levels", type=int, default=3)
    parser.add_argument("--base-quantum", type=float, default=0.5)
    parser.add_argument("--boost-interval", type=float, default=5.0)
    parser.add_argument("--max-batch", type=int, default=4)
    parser.add_argument("--no-aging", action="store_true")
    parser.add_argument("--sync-dispatch", action="store_true", help="MLFQ 回到 v1 整批同步派发（复现历史数据）")
    parser.add_argument("--no-preemptive", action="store_true", help="关闭 MLFQ R5 抢占")
    parser.add_argument("--no-admission", action="store_true", help="关闭 MLFQ 准入控制（消融组）")
    parser.add_argument("--token-budget", type=int, default=None, help="每 Agent Token 预算；缺省不启用")
    parser.add_argument("--save-cost", type=float, default=0.0, help="每次上下文保存耗时（秒）")
    parser.add_argument("--restore-cost", type=float, default=0.0, help="每次上下文恢复耗时（秒）")
    parser.add_argument("--tokens-per-second", type=float, default=40.0)
    parser.add_argument("--out", default=str(Path(__file__).parent / "results"))
    args = parser.parse_args(argv)

    policies = [p.strip() for p in args.policies.split(",") if p.strip()]
    if args.include_broken_rr and "rr" not in policies:
        policies.append("rr")

    tasks = generate(
        n=args.n,
        seed=args.seed,
        scenario=args.scenario,
        arrival_rate=args.rate,
        agents=args.agents,
        scale=args.scale,
        profile=args.profile,
    )
    workload_info = describe(tasks)

    print("=" * 68)
    print(f"负载: scenario={args.scenario} profile={args.profile} n={args.n} seed={args.seed} agents={args.agents}")
    print(f"      {json.dumps(workload_info, ensure_ascii=False)}")
    print(f"并发名额: {args.max_concurrency}   策略: {policies}  重复: {args.repeats} 轮")
    print("=" * 68)

    common_cfg = {
        "batch_interval": args.fifo_batch_interval,
        "time_slice": args.time_slice,
        "levels": args.levels,
        "base_quantum": args.base_quantum,
        "boost_interval": args.boost_interval,
        "max_batch": args.max_batch,
        "enable_aging": not args.no_aging,
        "async_dispatch": not args.sync_dispatch,
        "preemptive": not args.no_preemptive,
        "enable_admission": not args.no_admission,
        "max_llm_concurrency": args.max_concurrency,
        "default_token_budget": args.token_budget,
    }

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    all_rows: List[Dict[str, Any]] = []
    for policy in policies:
        # 并发限制放在哪一层：
        # - MLFQ（开准入）：调度器准入点控制名额，Mock 不再设信号量，
        #   否则排队发生在硬件层（FCFS），调度策略失去意义；
        # - FIFO / RR / 关准入的 MLFQ：它们本来就把请求直接压给后端，
        #   名额由 Mock 信号量模拟「硬件核数」。
        if policy == "mlfq" and not args.no_admission:
            mock_concurrency = None
        else:
            mock_concurrency = args.max_concurrency
        policy_cfg = dict(common_cfg)
        if policy == "rr_fixed":
            policy_cfg["max_batch"] = args.rr_max_batch
        runs: List[Dict[str, Any]] = []
        for attempt in range(args.repeats):
            started = time.time()
            result = run_policy(
                policy,
                tasks,
                cfg=policy_cfg,
                mock_kwargs={
                    "max_concurrency": mock_concurrency,
                    "context_save_cost": args.save_cost,
                    "context_restore_cost": args.restore_cost,
                    "tokens_per_second": args.tokens_per_second,
                },
            )
            runs.append(result)
            summary = result["summary"]
            print(
                f"  [{policy} #{attempt + 1}] "
                f"{summary.get('count', 0)}/{args.n} 完成, "
                f"wait_p95={summary.get('wait_p95', float('nan')):.3f}s, "
                f"turn={summary.get('turnaround_p95', float('nan')):.3f}s, "
                f"吞吐={summary.get('throughput_rps', float('nan')):.2f}/s, "
                f"{time.time() - started:.1f}s"
            )
            if attempt == 0:
                write_csv(
                    out_dir / f"raw_{policy}.csv",
                    result["raw"],
                    ["agent", "kind", "level", "created", "start", "end", "wait", "turnaround", "service"],
                )
        all_rows.append(aggregate(runs))

    table = metrics_mod.format_table(all_rows)
    print("\n" + table)
    print(ascii_bars(all_rows, "wait_p95"))
    print()
    print(ascii_bars(all_rows, "turnaround_mean"))

    fields = ["policy", "count", "incomplete", "wall_time"] + AGG_KEYS + [
        "effective_compute_ratio"
    ] + [f"{k}_sd" for k in AGG_KEYS]
    write_csv(out_dir / "summary.csv", all_rows, fields)
    write_csv(
        out_dir / "workload.csv",
        [t.as_row() for t in tasks],
        ["agent", "arrival", "duration", "kind"],
    )

    md_lines = [
        "# AIOS 调度策略对比实验",
        "",
        f"- 场景：`{args.scenario}`，Agent 画像 `{args.profile}`，请求数 {args.n}，Agent {args.agents}，seed {args.seed}",
        f"- 模拟 LLM 并发名额：{args.max_concurrency}",
        f"- 重复：{args.repeats} 轮取均值",
        f"- 负载摘要：`{json.dumps(workload_info, ensure_ascii=False)}`",
        "",
        table,
        "```",
        ascii_bars(all_rows, "wait_p95"),
        "",
        ascii_bars(all_rows, "turnaround_mean"),
        "```",
        "",
        "## 按任务类型拆分（平均周转时间）",
        "",
    ]
    for row in all_rows:
        by_kind = row.get("by_kind") or {}
        parts = [
            f"{kind}={stats.get('turnaround_mean', float('nan')):.3f}s"
            for kind, stats in by_kind.items()
        ]
        md_lines.append(f"- **{row['policy']}**：" + ("，".join(parts) or "n/a"))

    md_path = out_dir / "summary.md"
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    print(f"\n结果已写入: {out_dir}")
    print(f"  - {out_dir / 'summary.csv'}")
    print(f"  - {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

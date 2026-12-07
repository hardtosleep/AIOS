"""E3：饥饿与老化实验（设计文档 §8.5）。

自变量：老化开/关（MLFQ）、低优先级（长任务）占比。
观测：最大等待时间、长任务周转、完成率 —— 验证 R4 防饥饿与等待上界。

用法::

    python experiments/run_e3.py [--repeats 3] [--out experiments/results_e3]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from experiments import metrics as metrics_mod  # noqa: E402
from experiments.harness import run_policy  # noqa: E402
from experiments.run_experiments import aggregate, write_csv, AGG_KEYS  # noqa: E402
from experiments.workload import generate, describe  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="E3 饥饿与老化")
    parser.add_argument("--n", type=int, default=60)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--rate", type=float, default=20.0)
    parser.add_argument("--out", default=str(Path(__file__).parent / "results_e3"))
    args = parser.parse_args(argv)

    # 长任务占 60%：持续的低层压力才能暴露饥饿
    mix = {"short": 0.2, "medium": 0.2, "long": 0.6}
    tasks = generate(
        n=args.n, seed=args.seed, scenario="poisson", arrival_rate=args.rate,
        mix=mix, agents=6, profile="typed",
    )
    print(f"E3 负载: {json.dumps(describe(tasks), ensure_ascii=False)}")

    base_cfg = {
        "batch_interval": 0.05,
        "time_slice": 0.5,
        "levels": 3,
        "base_quantum": 0.2,
        "boost_interval": 2.0,
        "max_batch": 4,
        "max_llm_concurrency": 1,
        "async_dispatch": True,
        "preemptive": True,
        "enable_admission": True,
    }

    variants = [
        ("fifo", "fifo", {}),
        ("rr_fixed", "rr_fixed", {"max_batch": 1}),
        ("mlfq_aging_on", "mlfq", {"enable_aging": True}),
        ("mlfq_aging_off", "mlfq", {"enable_aging": False, "boost_interval": 0}),
    ]

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for label, policy, overrides in variants:
        cfg = dict(base_cfg, **overrides)
        mock_conc = None if policy == "mlfq" else 1
        runs = []
        for i in range(args.repeats):
            result = run_policy(
                policy, tasks, cfg=cfg,
                mock_kwargs={"max_concurrency": mock_conc},
                timeout=90,
            )
            runs.append(result)
            s = result["summary"]
            print(
                f"  [{label} #{i+1}] {s.get('count')}/{args.n} 完成, "
                f"wait_max={s.get('wait_max', float('nan')):.2f}s, "
                f"long_turn={s.get('by_kind', {}).get('long', {}).get('turnaround_mean', float('nan')):.2f}s"
            )
        row = aggregate(runs)
        row["policy"] = label
        rows.append(row)

    fields = ["policy", "count", "incomplete", "wall_time"] + AGG_KEYS + ["effective_compute_ratio"]
    write_csv(out_dir / "summary.csv", rows, fields)
    write_csv(out_dir / "workload.csv", [t.as_row() for t in tasks],
              ["agent", "arrival", "duration", "kind"])

    lines = [
        "# E3 饥饿与老化", "",
        f"- 负载：n={args.n}，长任务占 60%，并发名额 1，seed={args.seed}，重复 {args.repeats} 轮", "",
        "| 变体 | 完成数 | 最大等待 | P95 等待 | 长任务周转 | 短任务周转 |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows:
        bk = r.get("by_kind", {})
        lines.append(
            f"| {r['policy']} | {r.get('count', 0)}/{args.n} "
            f"| {r.get('wait_max', float('nan')):.2f}s "
            f"| {r.get('wait_p95', float('nan')):.2f}s "
            f"| {bk.get('long', {}).get('turnaround_mean', float('nan')):.2f}s "
            f"| {bk.get('short', {}).get('turnaround_mean', float('nan')):.2f}s |"
        )
    (out_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    print(f"\n结果已写入 {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
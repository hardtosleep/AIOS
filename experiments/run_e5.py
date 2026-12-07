"""E5：资源感知准入实验（设计文档 §8.5）。

自变量：
  1. 并发名额 ∈ {1, 2, 3, 5}
  2. Token 预算 开/关（每 Agent 500 tokens，生成速度 200 tok/s 使其可触发）
  3. 消融：MLFQ 关老化 / MLFQ 关准入（名额退回硬件信号量）

观测：吞吐、Jain 公平指数、超额排队次数、预算拒绝次数、完成率。

用法::

    python experiments/run_e5.py [--repeats 3]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from experiments.harness import run_policy  # noqa: E402
from experiments.run_experiments import aggregate, write_csv, AGG_KEYS  # noqa: E402
from experiments.workload import generate, describe  # noqa: E402

CONCURRENCIES = [1, 2, 3, 5]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="E5 资源感知准入")
    parser.add_argument("--n", type=int, default=48)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--rate", type=float, default=25.0)
    parser.add_argument("--budget", type=int, default=500)
    parser.add_argument("--tps", type=float, default=200.0)
    parser.add_argument("--out", default=str(Path(__file__).parent / "results_e5"))
    args = parser.parse_args(argv)

    tasks = generate(
        n=args.n, seed=args.seed, scenario="poisson", arrival_rate=args.rate,
        agents=6, profile="typed",
    )
    print(f"E5 负载: {json.dumps(describe(tasks), ensure_ascii=False)}")

    base_cfg = {
        "batch_interval": 0.05,
        "time_slice": 0.5,
        "levels": 3,
        "base_quantum": 0.2,
        "boost_interval": 2.0,
        "max_batch": 4,
        "async_dispatch": True,
        "preemptive": True,
        "enable_admission": True,
        "enable_aging": True,
    }
    mock_base = {"tokens_per_second": args.tps}

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []

    def run_cell(label, policy, cfg, mock_conc, budget=None):
        cfg = dict(cfg, max_llm_concurrency=mock_conc if policy == "mlfq" else None,
                   default_token_budget=budget)
        runs = []
        for i in range(args.repeats):
            result = run_policy(
                policy, tasks, cfg=cfg,
                mock_kwargs=dict(
                    mock_base,
                    max_concurrency=None if (policy == "mlfq" and cfg["enable_admission"]) else mock_conc,
                ),
                timeout=60,
            )
            runs.append(result)
        row = aggregate(runs)
        row["policy"] = label
        row["concurrency"] = mock_conc
        row["budget"] = budget if budget is not None else "off"
        s = runs[0]["summary"]
        print(
            f"  [{label}] 完成 {s.get('count')}/{args.n}, "
            f"吞吐={s.get('throughput_rps', float('nan')):.2f}/s, "
            f"Jain={s.get('jain_fairness', float('nan')):.3f}, "
            f"名额拒绝={s.get('sch_denied_concurrency', 0)}, "
            f"预算拒绝={s.get('sch_denied_budget', 0)}"
        )
        rows.append(row)

    # ---- 并发名额扫描（预算关）----
    for conc in CONCURRENCIES:
        run_cell(f"mlfq_c{conc}", "mlfq", base_cfg, conc)
        run_cell(f"fifo_c{conc}", "fifo", base_cfg, conc)
        run_cell(f"rr_fixed_c{conc}", "rr_fixed", dict(base_cfg, max_batch=1), conc)

    # ---- Token 预算开/关（并发 2）----
    run_cell("mlfq_c2_budget_off", "mlfq", base_cfg, 2)
    run_cell(f"mlfq_c2_budget_{args.budget}", "mlfq", base_cfg, 2, budget=args.budget)

    # ---- 消融（并发 2）----
    run_cell("mlfq_c2_no_aging", "mlfq",
             dict(base_cfg, enable_aging=False, boost_interval=0), 2)
    run_cell("mlfq_c2_no_admission", "mlfq",
             dict(base_cfg, enable_admission=False), 2)

    fields = ["policy", "concurrency", "budget", "count", "incomplete", "wall_time"] + AGG_KEYS + ["effective_compute_ratio"]
    write_csv(out_dir / "summary.csv", rows, fields)
    write_csv(out_dir / "workload.csv", [t.as_row() for t in tasks],
              ["agent", "arrival", "duration", "kind"])

    lines = [
        "# E5 资源感知准入", "",
        f"- 负载：n={args.n}，seed={args.seed}，重复 {args.repeats} 轮；"
        f"Token 生成速度 {args.tps:.0f}/s，预算 {args.budget}/Agent", "",
        "| 配置 | 完成 | 吞吐(/s) | Jain | P95 等待(s) | 名额拒绝 | 预算拒绝 |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(
            f"| {r['policy']} | {r.get('count', 0)}/{args.n} "
            f"| {r.get('throughput_rps', float('nan')):.2f} "
            f"| {r.get('jain_fairness', float('nan')):.3f} "
            f"| {r.get('wait_p95', float('nan')):.2f} "
            f"| {r.get('sch_denied_concurrency', 0):.0f} "
            f"| {r.get('sch_denied_budget', 0):.0f} |"
        )
    (out_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    print(f"\n结果已写入 {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
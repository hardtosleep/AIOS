"""E4：时间片 / 队列级数 vs 上下文切换开销（设计文档 §8.5，核心创新实验）。

自变量：
  1. base_quantum ∈ {0.25, 0.5, 1, 2, 4} s × levels ∈ {2, 3, 4}
  2. 单次切换成本 (save+restore) ∈ {0, 0.02, 0.1, 0.2} s（固定 quantum=0.5）

观测：切换次数、总切换开销 C、有效计算占比、P95 周转、吞吐。
验证假设：时间片过小被切换开销吞噬、过大退化为 FIFO，存在平衡区间。

用法::

    python experiments/run_e4.py [--repeats 3] [--quick]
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

QUANTUMS = [0.25, 0.5, 1.0, 2.0, 4.0]
LEVELS = [2, 3, 4]
SWITCH_COSTS = [0.0, 0.02, 0.1, 0.2]  # save+restore 合计


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="E4 切换开销")
    parser.add_argument("--n", type=int, default=48)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--rate", type=float, default=20.0)
    parser.add_argument("--quick", action="store_true", help="只跑 quantum 扫描的一半组合")
    parser.add_argument("--out", default=str(Path(__file__).parent / "results_e4"))
    args = parser.parse_args(argv)

    tasks = generate(
        n=args.n, seed=args.seed, scenario="poisson", arrival_rate=args.rate,
        agents=6, profile="typed",
    )
    print(f"E4 负载: {json.dumps(describe(tasks), ensure_ascii=False)}")

    base_cfg = {
        "batch_interval": 0.05,
        "levels": 3,
        "quantum_ratio": 2.0,
        "boost_interval": 2.0,
        "max_batch": 4,
        "max_llm_concurrency": 1,
        "async_dispatch": True,
        "preemptive": True,
        "enable_admission": True,
        "enable_aging": True,
    }

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    def run_cell(policy: str, cfg: dict, save_cost: float, restore_cost: float, label: str):
        runs = []
        for i in range(args.repeats):
            result = run_policy(
                policy, tasks, cfg=cfg,
                mock_kwargs={
                    "max_concurrency": None if policy == "mlfq" else 1,
                    "context_save_cost": save_cost,
                    "context_restore_cost": restore_cost,
                },
                timeout=120,
            )
            runs.append(result)
        row = aggregate(runs)
        row["policy"] = label
        s = runs[0]["summary"]
        print(
            f"  [{label}] switches={s.get('mock_switches', 0)}, "
            f"C={s.get('mock_switch_cost_total', 0):.3f}s, "
            f"eff={row.get('effective_compute_ratio', float('nan')):.3f}, "
            f"turn_p95={s.get('turnaround_p95', float('nan')):.2f}s, "
            f"吞吐={s.get('throughput_rps', float('nan')):.2f}/s"
        )
        return row

    fields = ["policy", "count", "incomplete", "wall_time"] + AGG_KEYS + ["effective_compute_ratio"]

    # ---- 网格：quantum × levels，固定单次切换成本 0.04s（save=restore=0.02）----
    grid_rows = []
    quantums = QUANTUMS[::2] if args.quick else QUANTUMS
    for levels in LEVELS:
        for quantum in quantums:
            cfg = dict(base_cfg, levels=levels, base_quantum=quantum)
            label = f"mlfq_L{levels}_q{quantum}"
            row = run_cell("mlfq", cfg, 0.02, 0.02, label)
            row["levels"] = levels
            row["base_quantum"] = quantum
            grid_rows.append(row)
    # 参照：FIFO（无切换）与 RR（time_slice=0.5，max_batch=1）
    ref_fifo = run_cell("fifo", dict(base_cfg), 0.02, 0.02, "fifo_ref")
    ref_rr = run_cell("rr_fixed", dict(base_cfg, time_slice=0.5, max_batch=1), 0.02, 0.02, "rr_fixed_ref")
    grid_rows += [ref_fifo, ref_rr]
    write_csv(out_dir / "grid.csv", grid_rows, fields + ["levels", "base_quantum"])

    # ---- 切换成本扫描：固定 quantum=0.5 / levels=3 ----
    cost_rows = []
    for cost in SWITCH_COSTS:
        cfg = dict(base_cfg, base_quantum=0.5)
        row = run_cell("mlfq", cfg, cost / 2, cost / 2, f"mlfq_cost{cost}")
        row["switch_cost"] = cost
        cost_rows.append(row)
    write_csv(out_dir / "overhead.csv", cost_rows, fields + ["switch_cost"])

    lines = [
        "# E4 时间片 / 队列级数 vs 上下文切换开销", "",
        f"- 负载：n={args.n}，并发名额 1，seed={args.seed}，重复 {args.repeats} 轮",
        "- 网格固定单次切换成本 0.04s（save 0.02 + restore 0.02）", "",
        "## 网格（quantum × levels）", "",
        "| 配置 | 切换次数 | C 总计(s) | 有效计算占比 | P95 周转(s) | 吞吐(/s) |",
        "|---|---|---|---|---|---|",
    ]
    for r in grid_rows:
        lines.append(
            f"| {r['policy']} | {r.get('mock_switches', float('nan')):.0f} "
            f"| {r.get('mock_switch_cost_total', float('nan')):.3f} "
            f"| {r.get('effective_compute_ratio', float('nan')):.3f} "
            f"| {r.get('turnaround_p95', float('nan')):.2f} "
            f"| {r.get('throughput_rps', float('nan')):.2f} |"
        )
    lines += ["", "## 切换成本扫描（quantum=0.5, levels=3）", "",
              "| 单次成本(s) | 切换次数 | C 总计(s) | 有效计算占比 | P95 周转(s) |",
              "|---|---|---|---|---|"]
    for r in cost_rows:
        lines.append(
            f"| {r.get('switch_cost')} | {r.get('mock_switches', float('nan')):.0f} "
            f"| {r.get('mock_switch_cost_total', float('nan')):.3f} "
            f"| {r.get('effective_compute_ratio', float('nan')):.3f} "
            f"| {r.get('turnaround_p95', float('nan')):.2f} |"
        )
    (out_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n结果已写入 {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""把 E2–E5 的 CSV 结果画成报告插图（matplotlib，英文标签避免字体问题）。

用法::

    python experiments/plot_results.py

输入：results_e2/ results_e3/ results_e4/ results_e5/（先跑对应 run_*.py）
输出：experiments/results_figures/*.png
"""

from __future__ import annotations

import csv
import sys
from collections import defaultdict
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "results_figures"


def read_csv(path: Path):
    if not path.exists():
        print(f"  [skip] 缺少 {path}")
        return []
    with path.open(encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def f(row, key, default=float("nan")):
    try:
        return float(row.get(key, default))
    except (TypeError, ValueError):
        return default


def save(fig, name):
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / name
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)
    print(f"  [ok] {path}")


def plot_e2():
    rows = read_csv(ROOT / "results_e2" / "summary.csv")
    if not rows:
        return
    policies = [r["policy"] for r in rows]

    # 按任务类型拆分（来自 raw_<policy>.csv，首轮数据）
    kinds = ["short", "medium", "long"]
    means = {}
    for p in policies:
        raw = read_csv(ROOT / "results_e2" / f"raw_{p}.csv")
        by_kind = defaultdict(list)
        for r in raw:
            by_kind[r["kind"]].append(f(r, "turnaround"))
        means[p] = [
            sum(by_kind[k]) / len(by_kind[k]) if by_kind[k] else float("nan")
            for k in kinds
        ]
    fig, ax = plt.subplots(figsize=(7, 4))
    width = 0.25
    for i, p in enumerate(policies):
        xs = [j + (i - 1) * width for j in range(len(kinds))]
        ax.bar(xs, means[p], width, label=p)
    ax.set_xticks(range(len(kinds)))
    ax.set_xticklabels(kinds)
    ax.set_ylabel("Mean turnaround (s)")
    ax.set_title("E2: turnaround by task kind (concurrency=1)")
    ax.legend()
    save(fig, "fig_e2_turnaround_by_kind.png")

    fig, axes = plt.subplots(1, 2, figsize=(9, 3.6))
    for ax, key, title in [
        (axes[0], "wait_p95", "P95 wait (s)"),
        (axes[1], "throughput_rps", "Throughput (req/s)"),
    ]:
        ax.bar(policies, [f(r, key) for r in rows])
        ax.set_title(title)
    fig.suptitle("E2: policy comparison")
    save(fig, "fig_e2_wait_throughput.png")


def plot_e3():
    rows = read_csv(ROOT / "results_e3" / "summary.csv")
    if not rows:
        return
    labels = [r["policy"] for r in rows]
    fig, axes = plt.subplots(1, 2, figsize=(9, 3.6))
    axes[0].bar(labels, [f(r, "wait_max") for r in rows], color="tab:red")
    axes[0].set_title("Max wait (s) — starvation")
    axes[0].tick_params(axis="x", rotation=20)
    axes[1].bar(labels, [f(r, "wait_p95") for r in rows], color="tab:orange")
    axes[1].set_title("P95 wait (s)")
    axes[1].tick_params(axis="x", rotation=20)
    fig.suptitle("E3: aging on/off under long-heavy load")
    save(fig, "fig_e3_starvation.png")


def plot_e4():
    grid = read_csv(ROOT / "results_e4" / "grid.csv")
    if grid:
        fig, axes = plt.subplots(1, 2, figsize=(10, 4))
        for levels in sorted({int(f(r, "levels")) for r in grid if r["levels"]}):
            subset = sorted(
                [r for r in grid if f(r, "levels") == levels],
                key=lambda r: f(r, "base_quantum"),
            )
            xs = [f(r, "base_quantum") for r in subset]
            axes[0].plot(xs, [f(r, "effective_compute_ratio") for r in subset],
                         marker="o", label=f"levels={levels}")
            axes[1].plot(xs, [f(r, "turnaround_p95") for r in subset],
                         marker="o", label=f"levels={levels}")
        axes[0].set_xscale("log")
        axes[1].set_xscale("log")
        axes[0].set_xlabel("base quantum (s)")
        axes[1].set_xlabel("base quantum (s)")
        axes[0].set_ylabel("effective compute ratio")
        axes[1].set_ylabel("P95 turnaround (s)")
        axes[0].set_title("Useful work vs switching overhead")
        axes[1].set_title("Responsiveness")
        for ax in axes:
            ax.legend()
            ax.grid(alpha=0.3)
        fig.suptitle("E4: quantum x levels grid (switch cost 0.04s, concurrency=1)")
        save(fig, "fig_e4_grid.png")

    overhead = read_csv(ROOT / "results_e4" / "overhead.csv")
    if overhead:
        overhead = sorted(overhead, key=lambda r: f(r, "switch_cost"))
        xs = [f(r, "switch_cost") for r in overhead]
        fig, ax1 = plt.subplots(figsize=(7, 4))
        ax1.plot(xs, [f(r, "effective_compute_ratio") for r in overhead],
                 marker="o", color="tab:blue", label="effective compute ratio")
        ax1.set_xlabel("per-switch cost save+restore (s)")
        ax1.set_ylabel("effective compute ratio", color="tab:blue")
        ax2 = ax1.twinx()
        ax2.plot(xs, [f(r, "turnaround_p95") for r in overhead],
                 marker="s", color="tab:red", label="P95 turnaround")
        ax2.set_ylabel("P95 turnaround (s)", color="tab:red")
        ax1.grid(alpha=0.3)
        fig.suptitle("E4: switching cost sweep (quantum=0.5, levels=3)")
        save(fig, "fig_e4_overhead.png")


def plot_e5():
    rows = read_csv(ROOT / "results_e5" / "summary.csv")
    if not rows:
        return
    fig, axes = plt.subplots(1, 2, figsize=(10, 4))
    for policy, color in [("mlfq", "tab:blue"), ("fifo", "tab:gray"), ("rr_fixed", "tab:green")]:
        subset = sorted(
            [r for r in rows if r["policy"].startswith(policy + "_c")
             and r["policy"].count("_") == 1],
            key=lambda r: f(r, "concurrency"),
        )
        if not subset:
            continue
        xs = [f(r, "concurrency") for r in subset]
        axes[0].plot(xs, [f(r, "throughput_rps") for r in subset],
                     marker="o", color=color, label=policy)
        axes[1].plot(xs, [f(r, "jain_fairness") for r in subset],
                     marker="o", color=color, label=policy)
    axes[0].set_xlabel("LLM concurrency slots")
    axes[0].set_ylabel("Throughput (req/s)")
    axes[1].set_xlabel("LLM concurrency slots")
    axes[1].set_ylabel("Jain fairness index")
    for ax in axes:
        ax.legend()
        ax.grid(alpha=0.3)
    fig.suptitle("E5: admission concurrency sweep")
    save(fig, "fig_e5_concurrency.png")

    ablation = [r for r in rows if r["policy"] in
                ("mlfq_c2", "mlfq_c2_no_aging", "mlfq_c2_no_admission",
                 "mlfq_c2_budget_off", f"mlfq_c2_budget_500")]
    if ablation:
        labels = [r["policy"].replace("mlfq_c2", "mlfq") for r in ablation]
        fig, ax = plt.subplots(figsize=(8, 3.8))
        ax.bar(labels, [f(r, "jain_fairness") for r in ablation])
        ax.set_ylabel("Jain fairness index")
        ax.set_title("E5: ablations (concurrency=2)")
        ax.tick_params(axis="x", rotation=15)
        save(fig, "fig_e5_ablation.png")


def main() -> int:
    print("生成报告插图 →", OUT)
    plot_e2()
    plot_e3()
    plot_e4()
    plot_e5()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
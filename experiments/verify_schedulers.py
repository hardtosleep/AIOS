"""调度器接口契约自检。

组员改完代码先跑这个，能挡住 90% 的低级错误：
    python experiments/verify_schedulers.py

检查项：
  1. 三种策略都能按 9 参数契约构造；
  2. start/stop 不挂死（说明阻塞取数没泄漏）；
  3. 提交的请求全部被执行（end_time 非空）；
  4. MLFQScheduler.snapshot() 字段齐全；
  5. RRSchedulerFixed 对「单个 syscall」入参做容错；
  6. 上游 RRScheduler 仍然崩溃（证明缺陷真实存在，勿在实验里用）。
"""

from __future__ import annotations

import sys
import time
import traceback
from pathlib import Path
from typing import List

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from experiments.harness import build_scheduler, quiet  # noqa: E402
from experiments.mock_llm import MockLLMAdapter  # noqa: E402
from experiments.workload import generate  # noqa: E402

import queue  # noqa: E402

PASS, FAIL = "PASS", "FAIL"
results: List[tuple] = []


def check(name: str, fn) -> None:
    try:
        fn()
        results.append((name, PASS, ""))
        print(f"[PASS] {name}")
    except Exception as exc:
        results.append((name, FAIL, str(exc)))
        print(f"[FAIL] {name}: {exc}")


def _queues():
    return queue.Queue(), queue.Queue(), queue.Queue(), queue.Queue()


def _roundtrip(policy: str, cfg: dict | None = None) -> None:
    tasks = generate(n=6, seed=3, scenario="burst", agents=2, profile="mixed")
    llm_q, *_ = qs = _queues()
    mock = MockLLMAdapter(max_concurrency=1)
    scheduler = build_scheduler(policy, mock, qs, cfg or {})
    submitted = []
    with quiet():
        scheduler.start()
        try:
            for task in tasks:
                from aios.syscall.llm import LLMSyscall
                from cerebrum.llm.apis import LLMQuery

                sc = LLMSyscall(task.agent, LLMQuery(messages=[{"role": "user", "content": "x"}]))
                sc.set_created_time(time.time())
                sc.mock_duration = task.duration
                sc.task_kind = task.kind
                llm_q.put(sc)
                submitted.append(sc)

            deadline = time.time() + 20
            while time.time() < deadline:
                if all(s.get_end_time() is not None for s in submitted):
                    break
                time.sleep(0.005)
        finally:
            scheduler.active = False
            scheduler.stop()

    missing = [s for s in submitted if s.get_end_time() is None]
    assert not missing, f"{policy}: {len(missing)}/{len(submitted)} 个请求未完成"


def test_fifo():
    _roundtrip("fifo")


def test_rr_fixed():
    _roundtrip("rr_fixed")


def test_mlfq():
    _roundtrip("mlfq")
    tasks = generate(n=8, seed=5, scenario="burst", agents=2, profile="mixed")
    llm_q, *_ = qs = _queues()
    mock = MockLLMAdapter(max_concurrency=1)
    scheduler = build_scheduler("mlfq", mock, qs, {})
    snap = scheduler.snapshot()
    for key in ("levels", "quantums", "queue_depth", "admitted", "dispatched"):
        assert key in snap, f"snapshot 缺字段 {key}"
    assert isinstance(snap["quantums"], list) and len(snap["quantums"]) == snap["levels"]


def test_rr_fixed_single_arg():
    """上游崩溃的入参形态：直接传单个 syscall，修复版必须容错。"""
    from aios.syscall.llm import LLMSyscall
    from cerebrum.llm.apis import LLMQuery

    llm_q, *_ = qs = _queues()
    mock = MockLLMAdapter(max_concurrency=1)
    scheduler = build_scheduler("rr_fixed", mock, qs, {})
    sc = LLMSyscall("agent_x", LLMQuery(messages=[{"role": "user", "content": "x"}]))
    sc.set_created_time(time.time())
    sc.mock_duration = 0.01
    with quiet():
        scheduler._execute_batch_syscalls(sc, mock.execute_llm_syscalls, "LLM")
    assert sc.get_end_time() is not None, "单个 syscall 入参未被执行"


def test_upstream_rr_broken():
    """上游 RR 应当抛 TypeError；如果哪天不抛了，说明上游修了，需要更新文档。"""
    tasks = generate(n=2, seed=11, scenario="burst", agents=1, profile="mixed")
    llm_q, *_ = qs = _queues()
    mock = MockLLMAdapter(max_concurrency=1)
    scheduler = build_scheduler("rr", mock, qs, {})
    submitted = []
    with quiet():
        scheduler.start()
        try:
            for task in tasks:
                from aios.syscall.llm import LLMSyscall
                from cerebrum.llm.apis import LLMQuery

                sc = LLMSyscall(task.agent, LLMQuery(messages=[{"role": "user", "content": "x"}]))
                sc.set_created_time(time.time())
                sc.mock_duration = 0.01
                llm_q.put(sc)
                submitted.append(sc)
            time.sleep(1.5)
        finally:
            scheduler.active = False
            scheduler.stop()
    done = [s for s in submitted if s.get_end_time() is not None]
    assert not done, "上游 RR 竟然执行成功了，请复核 rr_scheduler.py:181"


def main() -> int:
    print("=" * 60)
    print("调度器接口契约自检")
    print("=" * 60)

    check("FIFOScheduler 全部请求完成", test_fifo)
    check("RRSchedulerFixed 全部请求完成", test_rr_fixed)
    check("MLFQScheduler 全部请求完成 + snapshot 完整", test_mlfq)
    check("RRSchedulerFixed 容忍单个 syscall 入参", test_rr_fixed_single_arg)
    check("上游 RRScheduler 仍然崩溃（已知缺陷）", test_upstream_rr_broken)

    failed = [r for r in results if r[1] == FAIL]
    print("-" * 60)
    print(f"合计 {len(results)} 项，通过 {len(results) - len(failed)}，失败 {len(failed)}")
    if failed:
        for name, _, err in failed:
            print(f"  ✗ {name}: {err}")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

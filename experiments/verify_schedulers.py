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


# ----------------------------------------------------------------------
# v2（W3）新增契约：中断恢复 / 抢占 / 准入 / 记账 / RR 轮转
# ----------------------------------------------------------------------
def _submit_one(llm_q, agent: str, duration: float, kind: str = "long"):
    from aios.syscall.llm import LLMSyscall
    from cerebrum.llm.apis import LLMQuery

    sc = LLMSyscall(agent, LLMQuery(messages=[{"role": "user", "content": "x"}]))
    sc.set_created_time(time.time())
    sc.mock_duration = duration
    sc.task_kind = kind
    llm_q.put(sc)
    return sc


def _wait_done(submitted, timeout: float = 30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if all(s.get_end_time() is not None for s in submitted):
            return True
        time.sleep(0.005)
    return False


def test_mlfq_interrupt_resume():
    """长任务被时间片切断后必须续跑到完成（恢复闭环）。"""
    llm_q, *_ = qs = _queues()
    mock = MockLLMAdapter(tokens_per_second=40.0)
    scheduler = build_scheduler(
        "mlfq", mock, qs,
        {"base_quantum": 0.05, "max_llm_concurrency": 1, "boost_interval": 0},
    )
    with quiet():
        scheduler.start()
        try:
            sc = _submit_one(llm_q, "agent_long", 0.3)
            assert _wait_done([sc]), "中断后未续跑到完成"
        finally:
            scheduler.active = False
            scheduler.stop()
    snap = mock.snapshot()
    assert snap["mock_switches"] >= 1, "没有发生时间片中断"
    assert snap["mock_resumes"] >= 1, "没有发生上下文恢复"
    resp = sc.get_response()
    assert resp is not None and resp.finished, "最终响应未标记完成"
    # 恢复闭环：总有效执行时间 ≈ 任务时长（不能每次从头重跑）
    assert snap["mock_executed_duration"] < 0.5, "续跑疑似从头重算"


def test_mlfq_preemption():
    """R5：名额已满时，Q0 新任务应抢占正在执行的低层任务。"""
    llm_q, *_ = qs = _queues()
    mock = MockLLMAdapter()
    scheduler = build_scheduler(
        "mlfq", mock, qs,
        {
            "levels": 2,
            "base_quantum": 0.05,
            "quantum_ratio": 2.0,
            "max_llm_concurrency": 1,
            "boost_interval": 0,
        },
    )
    with quiet():
        scheduler.start()
        try:
            long_sc = _submit_one(llm_q, "agent_batch", 1.5)
            time.sleep(0.2)  # 长任务已被降级到 Q1 并在飞
            short_sc = _submit_one(llm_q, "agent_chat", 0.05, kind="short")
            assert _wait_done([long_sc, short_sc]), "抢占后请求未完成"
        finally:
            scheduler.active = False
            scheduler.stop()
    snap = scheduler.snapshot()
    assert snap["preemptions"] >= 1, "未触发 R5 抢占"
    assert mock.snapshot()["mock_preemptions"] >= 1, "后端未响应抢占标志"


def test_mlfq_admission_cap():
    """并发名额：在飞请求数不得超过 max_llm_concurrency。"""
    llm_q, *_ = qs = _queues()
    mock = MockLLMAdapter()
    scheduler = build_scheduler(
        "mlfq", mock, qs, {"max_llm_concurrency": 2, "boost_interval": 0},
    )
    submitted = []
    with quiet():
        scheduler.start()
        try:
            for i in range(8):
                submitted.append(
                    _submit_one(llm_q, f"agent_{i}", 0.08, kind="short")
                )
            assert _wait_done(submitted), "准入控制下有请求未完成"
        finally:
            scheduler.active = False
            scheduler.stop()
    snap = scheduler.snapshot()
    assert snap["max_inflight"] <= 2, f"在飞数 {snap['max_inflight']} 超过名额 2"
    assert snap["denied_concurrency"] >= 1, "从未发生名额不足回队"


def test_mlfq_token_ledger():
    """Token 预算：按真实用量记账并扣减预算。"""
    llm_q, *_ = qs = _queues()
    mock = MockLLMAdapter(tokens_per_second=40.0)
    scheduler = build_scheduler(
        "mlfq", mock, qs,
        {"max_llm_concurrency": 1, "default_token_budget": 10000, "boost_interval": 0},
    )
    with quiet():
        scheduler.start()
        try:
            sc = _submit_one(llm_q, "agent_budget", 0.2)
            assert _wait_done([sc]), "预算开启时请求未完成"
        finally:
            scheduler.active = False
            scheduler.stop()
    snap = scheduler.snapshot()
    used = snap["ledger"]["tokens_used"].get("agent_budget", 0)
    assert used > 0, "Token 记账为 0"
    remaining = scheduler.admission.snapshot()["budget_remaining"]
    assert remaining.get("agent_budget", 10000) < 10000, "预算未被扣减"


def test_rr_fixed_rotation():
    """RR 对照组：时间片用尽回队轮转，最终完成。"""
    llm_q, *_ = qs = _queues()
    mock = MockLLMAdapter()
    scheduler = build_scheduler(
        "rr_fixed", mock, qs, {"time_slice": 0.05, "max_batch": 1},
    )
    with quiet():
        scheduler.start()
        try:
            sc = _submit_one(llm_q, "agent_rr", 0.3)
            assert _wait_done([sc]), "RR 轮转后请求未完成"
        finally:
            scheduler.active = False
            scheduler.stop()
    snap = scheduler.snapshot()
    assert snap["requeues"] >= 1, "RR 未发生回队轮转"
    assert sc.get_response().finished, "RR 最终响应未完成"


def main() -> int:
    print("=" * 60)
    print("调度器接口契约自检")
    print("=" * 60)

    check("FIFOScheduler 全部请求完成", test_fifo)
    check("RRSchedulerFixed 全部请求完成", test_rr_fixed)
    check("MLFQScheduler 全部请求完成 + snapshot 完整", test_mlfq)
    check("RRSchedulerFixed 容忍单个 syscall 入参", test_rr_fixed_single_arg)
    check("上游 RRScheduler 仍然崩溃（已知缺陷）", test_upstream_rr_broken)
    check("MLFQ 时间片中断后恢复续跑（闭环）", test_mlfq_interrupt_resume)
    check("MLFQ R5 高层抢占低层", test_mlfq_preemption)
    check("MLFQ 并发名额不超限", test_mlfq_admission_cap)
    check("MLFQ Token 预算记账与扣减", test_mlfq_token_ledger)
    check("RR(fixed) 时间片用尽回队轮转", test_rr_fixed_rotation)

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

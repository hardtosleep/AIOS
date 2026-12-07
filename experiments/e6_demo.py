"""E6 辅助演示：真实 Ollama 后端上的长短请求混合（标准库实现）。

前置：start-ollama.bat 与 start-kernel.bat 已启动，
config.yaml 建议 scheduler.policy=mlfq、llms.use_context_manager=true、
mlfq.base_quantum=0.5（演示 text-based 时间片中断与续跑）。

用法::

    python experiments/e6_demo.py [--long-tokens 400] [--short-agents 2]

观测：短请求应先于长请求完成（MLFQ 保交互）；长请求经多次中断后
仍返回完整文本（恢复闭环）。内核日志可见 suspend / 续跑轨迹。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import time
import urllib.request

BASE = "http://127.0.0.1:8000"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post_query(agent: str, prompt: str, max_new_tokens: int):
    payload = {
        "agent_name": agent,
        "query_type": "llm",
        "query_data": {
            "llms": [{"name": "qwen3:1.7b", "backend": "ollama"}],
            "messages": [{"role": "user", "content": prompt}],
            "action_type": "chat",
            "message_return_type": "text",
            "max_new_tokens": max_new_tokens,
        },
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        BASE + "/query", data=data,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    t0 = time.time()
    with OPENER.open(req, timeout=600) as r:
        body = json.loads(r.read().decode("utf-8"))
    elapsed = time.time() - t0
    resp = body.get("response") or {}
    message = getattr(resp, "response_message", None)
    if message is None and isinstance(resp, dict):
        message = resp.get("response_message")
    if message is None:
        message = str(resp)
    return {
        "agent": agent,
        "http": r.status,
        "elapsed": round(elapsed, 2),
        "chars": len(message or ""),
        "waiting_times": body.get("waiting_times"),
        "turnaround_times": body.get("turnaround_times"),
        "preview": (message or "")[:80],
        "text": message or "",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--long-tokens", type=int, default=400)
    parser.add_argument("--short-agents", type=int, default=2)
    args = parser.parse_args()

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.short_agents + 1) as pool:
        long_fut = pool.submit(
            post_query, "agent_batch",
            "Write a detailed 300-word essay about CPU scheduling in operating systems. /no_think",
            args.long_tokens,
        )
        time.sleep(0.5)  # 让长请求先入队并开始执行
        short_futs = [
            pool.submit(post_query, f"agent_chat_{i}", "Reply with exactly: AIOS OK /no_think", 32)
            for i in range(args.short_agents)
        ]
        for fut in [long_fut] + short_futs:
            results.append(fut.result())

    results.sort(key=lambda r: r["elapsed"])
    print(json.dumps(results, ensure_ascii=False, indent=2))
    short_done = [r["elapsed"] for r in results if r["agent"].startswith("agent_chat")]
    long_done = [r["elapsed"] for r in results if r["agent"] == "agent_batch"]
    if short_done and long_done and max(short_done) < long_done[0]:
        print("DEMO PASS: 短请求先于长请求完成（MLFQ 保交互）")
        return 0
    print("DEMO NOTE: 短请求未全部先完成，检查 policy 与 quantum 配置")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
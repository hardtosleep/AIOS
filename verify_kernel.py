"""AIOS kernel smoke test (standard library only, no extra deps).

Usage:
    python verify_kernel.py status
    python verify_kernel.py query --agents 3 --prompt "Say OK"
    python verify_kernel.py all

Exit code 0 means every check passed. Used for V1/V2 validation and
for team members to re-verify the environment after a fresh clone.
"""
import argparse
import concurrent.futures
import json
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"
# Always bypass the machine-wide proxy for localhost traffic.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def get(path, timeout=15):
    with OPENER.open(BASE + path, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def post(path, payload, timeout=240):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        BASE + path,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.time()
    with OPENER.open(req, timeout=timeout) as r:
        body = json.loads(r.read().decode("utf-8"))
    return r.status, body, time.time() - t0


def check_status():
    print("=== kernel status ===")
    ok = True
    for path in ("/status", "/core/status", "/core/llms/list"):
        try:
            code, body = get(path)
            text = json.dumps(body, ensure_ascii=False)
            print(f"  GET {path:22s} HTTP {code}  {text[:260]}")
            ok &= code == 200
        except Exception as e:
            print(f"  GET {path:22s} FAILED: {e}")
            ok = False
    return ok


def build_payload(agent_name, prompt):
    return {
        "agent_name": agent_name,
        "query_type": "llm",
        "query_data": {
            "llms": [{"name": "qwen3:1.7b", "backend": "ollama"}],
            "messages": [{"role": "user", "content": prompt}],
            "action_type": "chat",
            "message_return_type": "text",
            "max_new_tokens": 32,
        },
    }


def check_query(agents, prompt):
    print(f"=== concurrent LLM syscalls ({agents} agents) ===")
    ok = True
    with concurrent.futures.ThreadPoolExecutor(max_workers=agents) as pool:
        futures = {
            pool.submit(post, "/query", build_payload(f"agent_{i}", prompt)): i
            for i in range(agents)
        }
        for fut in concurrent.futures.as_completed(futures):
            i = futures[fut]
            try:
                code, body, elapsed = fut.result()
                text = json.dumps(body, ensure_ascii=False)
                print(f"  agent_{i}: HTTP {code}  {elapsed:.2f}s  {text[:300]}")
                ok &= code == 200
            except urllib.error.HTTPError as e:
                print(f"  agent_{i}: HTTP {e.code}  {e.read().decode('utf-8')[:300]}")
                ok = False
            except Exception as e:
                print(f"  agent_{i}: FAILED: {e}")
                ok = False
    return ok


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["status", "query", "all"])
    parser.add_argument("--agents", type=int, default=3)
    parser.add_argument("--prompt", default="Reply with exactly: AIOS OK /no_think")
    args = parser.parse_args()

    ok = True
    if args.action in ("status", "all"):
        ok &= check_status()
    if args.action in ("query", "all"):
        ok &= check_query(args.agents, args.prompt)

    print("=== RESULT:", "PASS" if ok else "FAIL", "===")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

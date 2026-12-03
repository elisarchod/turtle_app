#!/usr/bin/env python3
"""Talk to the Turtle App home-theater assistant over its HTTP API (stdlib only).

  health                       find a live Turtle App instance and print its base URL
  chat MESSAGE [--thread ID]   send one message (MESSAGE "-" reads stdin), print Turtle's reply
  smoke [--prompts FILE]       run read-only smoke prompts covering all four agents

Target: --url or TURTLE_API_URL (comma-separated list allowed); otherwise the known hosts are
probed. Exit codes: 0 ok, 1 smoke FAILs, 2 not reachable / not Turtle / inconclusive,
3 server error, 4 request rejected, 5 timeout.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HOSTS = ("192.168.1.205", "192.168.1.250")
PORTS = (8202, 9002, 8000)  # docker-compose mapping, older docs, bare uvicorn
DEFAULT_CANDIDATES = [f"http://{h}:{p}" for p in PORTS for h in HOSTS] + [
    f"http://localhost:{p}" for p in (8000, 8202, 9002)
]
OK, SMOKE_FAILED, UNREACHABLE, SERVER_ERROR, REJECTED, TIMED_OUT = 0, 1, 2, 3, 4, 5
START_HINT = """Nothing was started. To start it:
  home server (in turtle-app/build/):  docker compose --profile mcp --profile api up -d
  local dev (repo root, port 8000):    uv run turtle-app-server
Set TURTLE_API_URL (or pass --url) if it listens somewhere else."""
LOG_HINT = "traceback is in the API container log on the host: docker logs --tail 200 turtle-api-server"
ERROR_MARKERS = ("failed", "error", "exception", "iteration limit", "no response generated",
                 "no message provided")
SMOKE_PROMPTS = [
    {"name": "movie_info", "agent": "movie_details_retriever_agent",
     "message": "Tell me about Terminator 2: Judgment Day. What is the plot and who stars in it?",
     "expect_any": ["Connor", "T-1000", "T-800", "Schwarzenegger", "Cameron"]},
    {"name": "thread_follow_up", "agent": "movie_details_retriever_agent",
     "same_thread_as": "movie_info", "message": "Who directed it?",
     "expect_any": ["Cameron"], "on_miss": "info"},
    {"name": "library", "agent": "library_manager_agent",
     "message": "Which movies do I already have in my library?"},
    {"name": "download_status", "agent": "movies_download_manager",
     "message": "What's downloading right now, and what's the progress on each?"},
    {"name": "subtitle_search", "agent": "subtitle_manager_agent",
     "message": "Search for English subtitles for Inception (2010). "
                "Just list what you find, don't download anything.",
     "expect_any": ["subtitle", ".srt"]},
]


class ProxyBlocked(Exception):
    """The Claude Code sandbox proxy refused this host (not in the call's allowed_domains)."""


def _env_proxies() -> dict[str, str]:
    return {k: v for k, v in urllib.request.getproxies_environment().items() if k != "no"}


_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_PROXIED = (urllib.request.build_opener(urllib.request.ProxyHandler(_env_proxies()))
            if _env_proxies() else None)


def _open(opener: urllib.request.OpenerDirector, req: urllib.request.Request,
          timeout: float) -> tuple[int, str, str]:
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.headers.get("content-type", ""), resp.read().decode(
                errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.headers.get("X-Proxy-Error") == "blocked-by-allowlist":
            raise ProxyBlocked(urllib.parse.urlsplit(req.full_url).hostname) from None
        return exc.code, exc.headers.get("content-type", ""), exc.read().decode(errors="replace")


def request(method: str, url: str, payload: dict | None = None,
            timeout: float = 10.0) -> tuple[int, str, str]:
    """Return (status, content_type, body); retries via the env proxy if direct is EPERM."""
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        return _open(_DIRECT, req, timeout)
    except urllib.error.URLError as exc:
        reason = exc.reason
        sandboxed = isinstance(reason, OSError) and reason.errno in (errno.EPERM, errno.EACCES)
        if _PROXIED is None or not sandboxed:
            raise
    return _open(_PROXIED, req, timeout)


def _is_timeout(exc: BaseException) -> bool:
    return isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)


def _reason(exc: BaseException) -> str:
    if _is_timeout(exc):
        return "timed out"
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, ConnectionRefusedError):
        return "connection refused"
    return str(reason) or type(reason).__name__


def _json(body: str):
    try:
        return json.loads(body)
    except ValueError:
        return None


def _blocked_msg(host: object) -> str:
    return f'blocked by the sandbox proxy - re-run with allowed_domains ["{host}"]'


def probe(base: str, timeout: float = 4.0) -> tuple[bool, str]:
    """Check one base URL; only Turtle's own /health JSON counts as up."""
    try:
        status, ctype, body = request("GET", base + "/health", timeout=timeout)
    except ProxyBlocked as exc:
        return False, _blocked_msg(exc)
    except (urllib.error.URLError, OSError) as exc:
        return False, f"unreachable ({_reason(exc)})"
    data = _json(body)
    if status == 200 and isinstance(data, dict) and data.get("status") == "healthy" \
            and {"time", "uptime"} <= data.keys():
        return True, f"Turtle App healthy (server time {data['time']})"
    if data is None and status >= 500:
        return False, f"unreachable (HTTP {status} {body.strip()[:30]!r} - nothing listening?)"
    if data is None:
        return False, (f"HTTP {status} from a different service, not Turtle "
                       f"({ctype or 'no content-type'}: {body.strip()[:40]!r})")
    return False, f"HTTP {status}, not a Turtle health payload: {body.strip()[:80]!r}"


def candidates(url_arg: str | None) -> list[str]:
    raw = url_arg or os.environ.get("TURTLE_API_URL", "")
    urls = [u.strip().rstrip("/") for u in raw.split(",") if u.strip()]
    return [u if "://" in u else f"http://{u}" for u in urls] or DEFAULT_CANDIDATES


def discover(url_arg: str | None) -> tuple[str | None, list[tuple[str, bool, str]]]:
    """Probe candidates in parallel; return (first healthy URL by priority, report)."""
    bases = candidates(url_arg)
    with ThreadPoolExecutor(max_workers=len(bases)) as pool:
        results = list(pool.map(probe, bases))
    report = [(b, ok, detail) for b, (ok, detail) in zip(bases, results)]
    return next((b for b, ok, _ in report if ok), None), report


def print_discovery(base: str | None, report: list[tuple[str, bool, str]]) -> None:
    for b, _, detail in report:
        print(f"  {b:<28} {detail}")
    blocked = [b for b, _, d in report if "sandbox proxy" in d]
    if base:
        print(f"\nUP: {base}\nPass --url {base} to the next commands.")
    elif blocked:
        hosts = sorted({urllib.parse.urlsplit(b).hostname for b in blocked})
        print("\nINCONCLUSIVE: the sandbox proxy blocked some hosts, so Turtle may still be up."
              f"\nRe-run with allowed_domains {json.dumps(hosts)}.")
    else:
        print(f"\nDOWN: no Turtle App instance answered.\n{START_HINT}")


def _fail(code: int, base: str, msg: str, start: float, status: int | None = None) -> dict:
    return {"exit": code, "url": base, "error": msg, "status": status,
            "elapsed_s": round(time.monotonic() - start, 1)}


def send(base: str, message: str, thread: str | None, timeout: float, retries: int = 3) -> dict:
    """POST /chat, retrying warm-up 503s; return a result dict carrying an exit code."""
    start = time.monotonic()
    for attempt in range(retries + 1):
        try:
            status, ctype, body = request("POST", base + "/chat",
                                          {"message": message, "thread_id": thread}, timeout)
        except ProxyBlocked as exc:
            return _fail(UNREACHABLE, base, _blocked_msg(exc), start)
        except (urllib.error.URLError, OSError) as exc:
            if _is_timeout(exc):
                return _fail(TIMED_OUT, base, f"no reply within {timeout:.0f}s; the workflow may "
                             "still be running - retry with a longer --timeout", start)
            return _fail(UNREACHABLE, base, f"cannot reach {base}: {_reason(exc)}", start)
        if status == 503 and attempt < retries and _json(body) is not None:
            time.sleep(5)
            continue
        break
    return _interpret(status, ctype, body, base, start)


def _interpret(status: int, ctype: str, body: str, base: str, start: float) -> dict:
    data = _json(body)
    if status == 200 and isinstance(data, dict) and "response" in data:
        return {"exit": OK, "url": base, "status": 200, "thread_id": data.get("thread_id"),
                "response": data["response"], "elapsed_s": round(time.monotonic() - start, 1)}
    detail = data.get("detail") if isinstance(data, dict) else None
    if data is None and status >= 500:
        msg = f"no Turtle reply (HTTP {status} {body.strip()[:30]!r}) - server down or restarting?"
        return _fail(UNREACHABLE, base, msg, start, status)
    if data is None or status == 404:
        msg = (f"HTTP {status} from {base}/chat is not a Turtle App reply "
               f"({ctype or 'no content-type'}: {body.strip()[:60]!r})")
        return _fail(UNREACHABLE, base, msg, start, status)
    if status == 503:
        return _fail(SERVER_ERROR, base, f"still initializing after retries: {detail}", start, 503)
    if status >= 500:
        msg = f"HTTP {status} {detail!r} - the workflow raised an exception; {LOG_HINT}"
        return _fail(SERVER_ERROR, base, msg, start, status)
    return _fail(REJECTED, base, f"request rejected (HTTP {status}): {detail}", start, status)


def resolve(url_arg: str | None) -> str | None:
    """Use a single explicit URL as-is; otherwise discover, printing the report if down."""
    urls = candidates(url_arg)
    if (url_arg or os.environ.get("TURTLE_API_URL")) and len(urls) == 1:
        return urls[0]
    base, report = discover(url_arg)
    if base is None:
        print_discovery(base, report)
    return base


def cmd_health(args: argparse.Namespace) -> int:
    base, report = discover(args.url)
    print_discovery(base, report)
    return OK if base else UNREACHABLE


def cmd_chat(args: argparse.Namespace) -> int:
    message = sys.stdin.read().strip() if args.message == "-" else args.message
    if not message.strip():
        print("ERROR: empty message; nothing was sent")
        return REJECTED
    base = resolve(args.url)
    if base is None:
        return UNREACHABLE
    result = send(base, message, args.thread, args.timeout)
    if result["exit"] != OK:
        print(f"ERROR ({result['elapsed_s']}s via {base}): {result['error']}")
        return result["exit"]
    origin = "continued" if args.thread else "new thread"
    print(f"thread_id: {result['thread_id']} ({origin})")
    print(f"elapsed:   {result['elapsed_s']}s via {base}")
    print("--- Turtle replied ---")
    print(result["response"])
    if result["response"].strip() == message.strip():
        print("--- note: the reply echoes your message: the supervisor went straight to FINISH "
              "(or named an unknown agent), so no agent ran ---")
    return OK


def grade(spec: dict, result: dict, sent: str) -> tuple[str, str]:
    """Mechanical verdict for one smoke reply: PASS / WARN / FAIL / INFO."""
    if result["exit"] != OK:
        return "FAIL", result["error"]
    text = (result["response"] or "").strip()
    if not text:
        return "FAIL", "empty reply"
    if text == sent.strip():
        return "FAIL", "reply echoes the request: supervisor went straight to FINISH, no agent ran"
    low = text.lower()
    marker = next((m for m in ERROR_MARKERS if m in low), None)
    if marker:
        return "WARN", f"reply mentions '{marker}'"
    expect = spec.get("expect_any") or []
    if expect and not any(e.lower() in low for e in expect):
        return ("INFO" if spec.get("on_miss") == "info" else "WARN"), f"none of {expect} in reply"
    return "PASS", ""


def load_prompts(path: str | None) -> list[dict]:
    if not path:
        return SMOKE_PROMPTS
    with open(path) as f:
        specs = json.load(f)
    names: set[str] = set()
    for spec in specs:
        if not spec.get("name") or not spec.get("message"):
            raise SystemExit(f"each prompt needs 'name' and 'message': {spec}")
        if spec.get("same_thread_as") and spec["same_thread_as"] not in names:
            raise SystemExit(f"same_thread_as must name an earlier prompt: {spec}")
        names.add(spec["name"])
    return specs


def cmd_smoke(args: argparse.Namespace) -> int:
    specs = load_prompts(args.prompts)
    base = resolve(args.url)
    if base is None:
        return UNREACHABLE
    print(f"Smoke test against {base}: {len(specs)} prompts, sequential, new thread unless noted")
    threads: dict[str, str | None] = {}
    rows = []
    for spec in specs:
        thread = threads.get(spec.get("same_thread_as", ""))
        result = send(base, spec["message"], thread, args.timeout)
        threads[spec["name"]] = result.get("thread_id")
        rows.append((spec, result, *grade(spec, result, spec["message"])))
    print_smoke(rows)
    return SMOKE_FAILED if any(r[2] == "FAIL" for r in rows) else OK


def print_smoke(rows: list[tuple[dict, dict, str, str]]) -> None:
    print(f"\n  {'#':<2} {'check':<18} {'expected agent':<30} {'HTTP':<5} {'time':<7} result")
    for i, (spec, res, verdict, why) in enumerate(rows, 1):
        http = str(res.get("status") or "-")
        took = f"{res['elapsed_s']}s"
        note = f"  {why}" if why else ""
        print(f"  {i:<2} {spec['name']:<18} {spec.get('agent', '?'):<30} {http:<5} {took:<7} "
              f"{verdict}{note}")
    counts = {v: sum(r[2] == v for r in rows) for v in ("PASS", "WARN", "FAIL", "INFO")}
    print("\nResult: " + ", ".join(f"{n} {v}" for v, n in counts.items() if n))
    print("\n--- replies (read them: the API does not say which agent answered) ---")
    for i, (spec, res, _, _) in enumerate(rows, 1):
        same = f", same thread as {spec['same_thread_as']}" if spec.get("same_thread_as") else ""
        print(f"[{i} {spec['name']}] thread {res.get('thread_id') or '-'}{same}")
        print(f"  sent: {spec['message']}")
        reply = res.get("response") if res["exit"] == OK else f"ERROR: {res['error']}"
        print(f"  got:  {reply[:600]}{' ...' if len(reply) > 600 else ''}\n")


def main() -> int:
    # The proxy fallback must carry LAN/loopback hosts too, but ProxyHandler re-reads no_proxy
    # (which lists 127.0.0.1 and 192.168.0.0/16) on every request; direct calls ignore env.
    for var in ("no_proxy", "NO_PROXY"):
        os.environ.pop(var, None)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", help="Turtle base URL(s), comma-separated; else TURTLE_API_URL")
    common.add_argument("--timeout", type=float,
                        help="seconds per /chat call (default: chat 180, smoke 110)")
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("health", parents=[common]).set_defaults(func=cmd_health)
    chat = sub.add_parser("chat", parents=[common])
    chat.add_argument("message", help='text to send, or "-" to read it from stdin')
    chat.add_argument("--thread", help="thread_id from an earlier reply, to continue it")
    chat.set_defaults(func=cmd_chat)
    smoke = sub.add_parser("smoke", parents=[common])
    smoke.add_argument("--prompts", help="JSON list of {name, message, agent?, expect_any?, "
                                         "on_miss?, same_thread_as?}")
    smoke.set_defaults(func=cmd_smoke)
    args = parser.parse_args()
    if args.timeout is None:  # smoke stays under Bash's 10-minute ceiling: 5 x 110 s
        args.timeout = 110.0 if args.cmd == "smoke" else 180.0
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

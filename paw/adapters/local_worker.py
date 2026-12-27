"""Run PAW queue tasks through Pi and a Tailnet OpenAI-compatible model."""

import argparse
import json
import logging
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext, suppress
from dataclasses import replace
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from paw.adapters import context_compiler, openai_short_tasks, pi_stats, prompt_cache, symbol_hints
from paw.adapters.ci_checks import _glob_re
from paw.adapters.process import detached, stop_tree
from paw.adapters.task_queue import QUEUE_REQUIRED, LeaseLost, TaskQueue, repository_workspace
from paw.config import HOME, load
from paw.owner_scope import PROTECTED_BASENAMES
from paw.store import db

MODEL = "mellum2.1-12b-a2.5b-instruct"
GUARD = Path(__file__).with_name("pi-worktree.mjs")
SANDBOX = Path("/usr/bin/sandbox-exec")
WORKERS = 2
ISSUE_HOME = HOME / "local-issues"
log = logging.getLogger("paw.local-worker")
READ_TOOLS = "read,grep,find,ls"


def api_url(value):
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not (parsed.hostname or "").endswith(".ts.net") or parsed.username is not None
            or parsed.query or parsed.fragment or parsed.path not in ("", "/", "/v1", "/v1/")):
        raise ValueError("Use a Tailnet HTTPS origin or its /v1 endpoint.")
    return f"https://{parsed.netloc}/v1"


def _sandbox_profile(runtime, workspace, writable):
    roots = [runtime, workspace] if writable else [runtime]
    writes = " ".join(f"(subpath {json.dumps(str(root))})" for root in roots)
    return (
        "(version 1) (allow default) (deny file-write*) "
        f'(allow file-write* (literal "/dev/null") {writes}) '
        r'(deny file-write* (regex #"/(\.git|\.paw-review)(/|$)")) '
        r'(deny file-read-data (regex #"/(\.env(\.[^/]*)?|\.git|secrets|credentials)(/|$)"))'
    )


def _output(stdout, model, pair=None):
    for line in reversed(stdout.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "agent_end":
            continue
        messages = event.get("messages") or [None]
        final = messages[-1]
        if (final and final.get("role") == "assistant" and final.get("model") == model
                and final.get("stopReason") == "stop"):
            text = "\n".join(part["text"] for part in final["content"] if part["type"] == "text").strip()
            if text:
                usage = [message["usage"] if isinstance(message.get("usage"), dict) else {}
                         for message in messages if isinstance(message, dict)
                         and message.get("role") == "assistant" and message.get("model") == model]
                if pair:
                    prompt_cache.record(*pair, usage, messages=messages)
                if usage and all(type(turn.get(key)) is int for turn in usage for key in ("input", "output")):
                    log.info("Mellum task tokens: input=%d output=%d", sum(turn["input"] for turn in usage),
                             sum(turn["output"] for turn in usage))
                    log.info("Pi input by turn: calls=%d first=%d later=%d peak=%d cache_read=%s", len(usage),
                             usage[0]["input"], sum(t["input"] for t in usage[1:]),
                             max(t["input"] for t in usage),
                             sum(t["cacheRead"] for t in usage)
                             if all(type(t.get("cacheRead")) is int for t in usage) else "unknown")
                return text
        break
    raise RuntimeError("Pi did not return a successful answer from the configured model.")


def _completed_tool_since(output, offset, *, final=False):
    """Check newly completed Pi JSON lines without repeating a prior report."""
    if isinstance(output, str):
        output = output.encode()
    if not output:
        return offset, False
    end = len(output) if final else output.rfind(b"\n") + 1
    completed = False
    for line in output[offset:end].splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (isinstance(event, dict) and event.get("type") == "tool_execution_end"
                and event.get("isError") is False):
            completed = True
    return end, completed


def inference(pi, base_url, model, workspace, prompt, *, writable=False, check=False,
              timeout=1800, heartbeat=None, progress=None, interval=15, stop=None, test_paths=None, navigation=""):
    original = prompt
    sent = context_compiler.compile_context(original, writable=writable, check=check)
    if navigation and writable and not check:
        sent = sent.replace("\n\nSpec:\n", "\n\n" + navigation + "\n\nSpec:\n", 1)
    prompt = sent
    with tempfile.TemporaryDirectory(prefix="paw-pi-") as name:
        runtime = Path(name).resolve()
        (runtime / "models.json").write_text(json.dumps({"providers": {"paw-local": {
            "baseUrl": base_url, "api": "openai-completions", "apiKey": "tailnet-local",
            "models": [{"id": model, "name": model, "reasoning": False, "input": ["text"],
                        "contextWindow": 32768, "maxTokens": 4096,
                        "compat": {"supportsStore": False, "supportsDeveloperRole": False}}],
        }}}), encoding="utf-8")
        env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "LC_ALL") if key in os.environ}
        env.update(TMPDIR=str(runtime), PAW_OWNER_FILES=json.dumps(sorted(PROTECTED_BASENAMES)))
        if test_paths:
            env["PAW_TEST_PATHS"] = json.dumps(["^" + _glob_re(path).pattern.removesuffix(r"\Z") + "$"
                                                for path in test_paths])
        tools = READ_TOOLS + (",edit,write" if writable else "")
        tool_args = ["--no-tools"] if check else ["--tools", tools, "--extension", str(GUARD)]
        if writable and not check:
            if os.environ.get("PAW_LLAMA_CPP_CACHE_PROMPT") == "1":
                env["PAW_LLAMA_CPP_CACHE_PROMPT"] = "1"
            tool_args.extend(["--extension", str(GUARD.with_name("pi-context.mjs"))])
        command = [str(SANDBOX), "-p", _sandbox_profile(runtime, workspace, writable), str(pi),
                   "--print", "--mode", "json", "--agent-dir", str(runtime), "--model", f"paw-local/{model}",
                   "--no-approve", "--no-extensions", "--no-context-files", "--no-mcp", "--no-skills",
                   "--no-session", "--no-prompt-templates", "--offline", *tool_args]
        with subprocess.Popen(command, cwd=workspace, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, **detached()) as process:
            mode = "review" if check else "edit" if writable else "read"
            if writable and not check:
                if test_paths:
                    mode = "red"
                elif prompt.startswith(context_compiler.PAW_PROMPT + "\n" + context_compiler.GREEN_HINT):
                    mode = "green"
            stats = pi_stats.Progress(mode)
            deadline = time.monotonic() + timeout
            offset = 0
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or (stop is not None and stop.is_set()):
                        raise RuntimeError("Local worker timed out or stopped.")
                    try:
                        stdout, _ = process.communicate(input=prompt, timeout=min(remaining, interval))
                        break
                    except subprocess.TimeoutExpired as expired:
                        stats.report(expired.output)
                        prompt = None
                        offset, completed = _completed_tool_since(expired.output, offset)
                        if completed and progress is not None:
                            progress()
                        elif heartbeat is not None:
                            heartbeat()
                if progress is not None and _completed_tool_since(stdout, offset, final=True)[1]:
                    progress()
                if process.returncode:
                    raise RuntimeError(f"Pi stopped with exit status {process.returncode}.")
                stats.report(stdout, final=True)
                return _output(stdout, model, (original, sent))
            finally:
                if process.poll() is None:
                    stop_tree(process)
                    try:
                        process.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate()


def _red_paths(title, config):
    from paw.adapters.ci_checks import matches
    from paw.orchestrator.tdd import FILE

    if not config or not config.get("test_paths"):
        raise ValueError("Missing RED path restrictions")
    paths = config["test_paths"]
    if not title.startswith("RED "):
        return paths
    names = title.split()[1:]
    if (len(names) != 1 or not re.fullmatch(FILE, names[0])
            or any(not re.fullmatch(r"tests/test_[a-zA-Z0-9_]+\.py", n)
                   or not matches(n, paths) for n in names)):
        raise ValueError("Invalid RED test target")
    return names


def _check_alignment(workspace, target, request, ask):
    from paw.orchestrator import tdd

    missing = []
    if not tdd.aligned(workspace, target, request, ask, missing=missing):
        suffix = ":" + ",".join(missing) if missing else ""
        raise RuntimeError("RED_ALIGNMENT_FAILED" + suffix)


def work_once(queue, repository, pi, base_url, model, stop, *, short_tasks=None, quality_config=None):
    if stop.is_set():
        return None
    owner = f"pi-{uuid.uuid4().hex}"
    task = queue.claim(owner, None, repository=repository)
    if task is None:
        return None
    key = task["id"]
    try:
        queue.report(owner, key, "working")
        workspace = Path(task["workspace"]).resolve()
        output = short_tasks(task, workspace) if short_tasks else None
        if stop.is_set():
            raise RuntimeError("Local worker stopped.")
        if not output:
            if quality_config and task["stage"] == "spec":
                raise RuntimeError("OpenAI did not produce an aligned product spec and test spec.")
            queue.report(owner, key, "working")
            red = task["stage"] == "tdd-tests"
            title = task.get("title", "")
            body = task["body"]
            paths = _red_paths(title, quality_config) if red else None
            target = paths[0] if red and title.startswith("RED ") and len(paths) == 1 else None
            new_red = (target and task["writable"] and os.environ.get("PAW_FIX_NEW_RED_FENCE") == "1"
                       and not body.startswith("Review saved RED ") and not os.path.lexists(workspace / target))
            phase = "red" if red else "green" if task["stage"] == "impl" else None
            invoke = partial(inference, pi, base_url, model, workspace,
                             heartbeat=lambda: queue.report(owner, key, "working"),
                             progress=lambda: queue.report(owner, key, "tool"),
                             interval=min(15, task["lease_seconds"] / 3), stop=stop)

            def run_model(prompt, **options):
                role = task["stage"]
                if options.get("check"):
                    role = "alignment"
                elif red:
                    role = "red-review" if body.startswith("Review saved RED ") else "red"
                navigation = ""
                if role == "impl" and options.get("writable"):
                    navigation = symbol_hints.hint(workspace, body)
                    if navigation:
                        options["navigation"] = navigation
                with prompt_cache.session(role, bool(navigation)):
                    return invoke(prompt, **options)

            with prompt_cache.measure(queue, task, repository, model):
                output = run_model(context_compiler.task_prompt(body, phase), writable=task["writable"],
                                   test_paths=paths)
                if target and not output.startswith("PAW_ASK:"):
                    from paw.orchestrator.red_context import constant_lines, preflight

                    if stop.is_set():
                        raise RuntimeError("Local worker stopped.")
                    queue.report(owner, key, "working")
                    if new_red:
                        from paw.adapters.deterministic_fixes import repair_new_red

                        repair_new_red(workspace, target, body)
                    if (workspace / target).resolve() != workspace / target or constant_lines(workspace / target):
                        raise RuntimeError("RED_INVALID_TARGET_OR_ASSERT")
                    if problem := preflight(workspace, target, body):
                        raise RuntimeError(problem)
                    _check_alignment(workspace, target, body, partial(run_model, check=True, writable=False))
        if output.startswith("PAW_ASK:") and output[8:].strip():
            status, output = "asked", output[8:].strip()[:4000]
        else:
            status = "done"
        queue.finish(owner, key, status, output)
    except LeaseLost:
        return key, "lease-lost"
    except (OSError, RuntimeError, ValueError) as error:
        if stop.is_set():
            with suppress(LeaseLost):
                queue.release(owner, key)
            return key, "requeued"
        with suppress(LeaseLost):
            queue.finish(owner, key, "failed", str(error))
        status = "failed"
    return key, status


def _run(cfg, repositories, pi, base_url, model, *, interval=None):
    stop = threading.Event()
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: stop.set())
    count = min(WORKERS, cfg.task_queue.max_concurrent)
    print(f"PAW workers for {', '.join(repositories)}: {count}", flush=True)
    queue = TaskQueue(cfg)

    def short_tasks(task, workspace, *, config):
        return openai_short_tasks.short_task(
            task, workspace, cfg.raw.get("openai_keychain_service", openai_short_tasks.KEYCHAIN_SERVICE),
            cfg.raw.get("openai_model", openai_short_tasks.MODEL),
            strict_quality=bool(config.get("quality")),
        )

    def watch(offset):
        order = repositories[offset:] + repositories[:offset]
        while not stop.is_set():
            worked = False
            for repository in order:
                config = cfg.repos[repository]
                cloud = (partial(short_tasks, config=config) if config.get("openai_short_tasks") is True else None)
                if result := work_once(queue, repository, pi, base_url, model, stop, short_tasks=cloud,
                                       quality_config=config.get("quality")):
                    worked = True
                    print(f"PAW task {result[0]}: {result[1]}", flush=True)
            if not worked:
                stop.wait(5)

    # Initialize journal mode and schema before starting concurrent first connections.
    with closing(db.connect(cfg.db_path)), ThreadPoolExecutor(max_workers=count) as pool:
        try:
            futures = [pool.submit(watch, i % len(repositories)) for i in range(count)]
            next_tick = 0.0
            while not stop.is_set():
                for future in futures:
                    if future.done():
                        future.result()
                if interval is not None and time.monotonic() >= next_tick:
                    from paw.cli import cmd_tick

                    try:
                        with closing(db.connect(cfg.db_path)) as conn:
                            summary = cmd_tick(cfg, conn, None, issue_only=True)
                        log.info("Issue cycle: %s", json.dumps(summary, ensure_ascii=False))
                    except Exception:
                        log.exception("Issue cycle failed; retrying on the next interval")
                    next_tick = time.monotonic() + interval
                stop.wait(1)
        finally:
            stop.set()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, type=api_url)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--pi", required=True, type=Path)
    parser.add_argument("--home", type=Path, help="PAW config and database directory")
    parser.add_argument("--repo", help="Configured owner/repository")
    parser.add_argument("--workers", type=int, choices=(1, WORKERS),
                        help="Override the local queue cap for this worker process")
    parser.add_argument("--interval", type=int, default=60, help="Seconds between automatic Issue cycles")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Check the local-model route without claiming a task")
    mode.add_argument("--run", action="store_true", help="Run the notebook worker until stopped")
    mode.add_argument("--autonomous", action="store_true", help="Poll GitHub and work Issues through Mellum")
    mode.add_argument("--install", action="store_true", help="Install and start the autonomous macOS LaunchAgent")
    args = parser.parse_args(argv)
    if not SANDBOX.is_file():
        parser.error("The local worker requires macOS sandbox-exec.")
    if args.run and not args.repo:
        parser.error("--run requires --repo owner/repository")
    automatic = args.autonomous or args.install
    if automatic and args.repo:
        parser.error("Select automatic repositories in config.yaml.")
    if args.interval < 15:
        parser.error("--interval must be at least 15 seconds.")
    pi = args.pi.resolve()
    try:
        if args.run or automatic:
            cfg = load((args.home or (ISSUE_HOME if automatic else HOME)).expanduser().resolve())
            if cfg.raw.get("starter") is True:
                from paw.starter import validate
                validate(cfg)
            if cfg.task_queue is None:
                raise ValueError(QUEUE_REQUIRED)
            if args.workers is not None or cfg.task_queue.max_concurrent > WORKERS:
                cfg = replace(cfg, raw={**cfg.raw, "task_queue": {
                    **cfg.raw["task_queue"], "max_concurrent": args.workers or WORKERS,
                }})
            repositories = tuple(cfg.repos) if automatic else (args.repo,)
            if not repositories:
                raise ValueError("Configure at least one repository in config.yaml.")
            for repository in repositories:
                repository_workspace(cfg, repository)
            if automatic:
                from paw.adapters.local_service import configure_github

                configure_github(cfg.me)
        with tempfile.TemporaryDirectory(prefix="paw-pi-check-") as empty:
            reply = inference(pi, args.base_url, args.model, Path(empty).resolve(),
                              "Reply with exactly PAW_LOCAL_OK.", check=True, timeout=120)
        if reply != "PAW_LOCAL_OK":
            raise ValueError("The selected model did not pass the exact-response probe.")
        print(f"PAW local inference OK ({args.model})", flush=True)
        if args.check:
            return
        if automatic:
            from paw.adapters.local_service import install, service_lock

            if args.install:
                install(cfg, pi, args.base_url, args.model, args.interval)
                return
            logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
        with service_lock(cfg.home) if automatic else nullcontext():
            _run(cfg, repositories, pi, args.base_url, args.model,
                 interval=args.interval if automatic else None)
    except (OSError, RuntimeError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()

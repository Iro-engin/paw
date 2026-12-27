"""Only aggregate event counts and elapsed time leave the Pi subprocess boundary."""
import json
import logging
import time


class Progress:
    def __init__(self, mode):
        self.started = self.last = time.monotonic()
        self.mode = mode
        self.offset = self.tools = self.errors = self.writes = self.turns = self.deltas = 0
        self.phase = "startup"
        self.pending = 0
        self.failed = dict.fromkeys(("read", "grep", "find", "ls", "edit", "write", "other"), 0)

    def report(self, raw, *, final=False):
        if not raw:
            return
        if isinstance(raw, str):
            raw = raw.encode()
        end = len(raw) if final else raw.rfind(b"\n") + 1
        for line in raw[self.offset:end].splitlines():
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "tool_execution_start":
                self.pending += 1
                self.tools += 1
                self.writes += event.get("toolName") in ("edit", "write")
                self.phase = "tool"
            elif kind == "tool_execution_end":
                self.pending = max(self.pending - 1, 0)
                if event.get("isError") is True:
                    self.errors += 1
                    tool = event.get("toolName")
                    self.failed[tool if isinstance(tool, str) and tool in self.failed else "other"] += 1
                self.phase = "tool" if self.pending else "model_wait"
            elif kind == "message_update":
                self.deltas += 1
                self.phase = "stream"
            elif kind == "turn_start":
                self.turns += 1
                self.phase = "model_wait"
        self.offset = end
        now = time.monotonic()
        if final or now - self.last >= 60:
            self.last = now
            logging.getLogger("paw.local-worker").info(
                "Pi stats mode=%s seconds=%d phase=%s turns=%d tools=%d errors=%d writes=%d updates=%d failed_tools=%s",
                self.mode, now - self.started, "finished" if final else self.phase, self.turns,
                self.tools, self.errors, self.writes, self.deltas,
                ",".join(f"{k}={v}" for k, v in self.failed.items() if v) or "-")

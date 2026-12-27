"""Narrow the model's view only. The queue, answers and history remain canonical."""
from contextlib import closing, contextmanager
from contextvars import ContextVar
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from paw.orchestrator import prompts

_current = ContextVar("paw_prompt_meter", default=None)
_session = ContextVar("paw_session", default=None)
FILE = "prompt-metrics.sqlite3"
SESSIONS = """CREATE TABLE IF NOT EXISTS worker_sessions(
 id INTEGER PRIMARY KEY, repo TEXT, issue INTEGER, stage TEXT, model TEXT,
 task_hash TEXT, role TEXT, hinted INTEGER, sample_id INTEGER UNIQUE REFERENCES samples(id))"""
TABLE = """CREATE TABLE IF NOT EXISTS samples(
 id INTEGER PRIMARY KEY, repo TEXT, issue INTEGER, stage TEXT, model TEXT,
 mode TEXT, before_bytes INTEGER, after_bytes INTEGER, input INTEGER, output INTEGER,
 cached INTEGER, old_tokens INTEGER, new_tokens INTEGER, digest TEXT,
 at INTEGER DEFAULT (unixepoch()), UNIQUE(mode,digest))"""


_TOOLS = ("grep", "find", "ls", "read", "edit", "write")
_COUNTERS = (*_TOOLS, "errors", "saved")
_TOOL_TABLE = """CREATE TABLE IF NOT EXISTS worker_tools(
 sample_id INTEGER PRIMARY KEY REFERENCES samples(id),
 grep INTEGER NOT NULL, find INTEGER NOT NULL, ls INTEGER NOT NULL, read INTEGER NOT NULL,
 edit INTEGER NOT NULL, write INTEGER NOT NULL, errors INTEGER NOT NULL, saved INTEGER NOT NULL)"""


def _tool_counts(messages, model):
    """Count paired results from the final Pi transcript only. None means unknown."""
    if not isinstance(messages, list) or not messages:
        return None
    counts = dict.fromkeys(_COUNTERS, 0)
    pending = {}
    seen = set()
    started = False
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            return None
        role = message.get("role")
        if role == "system" and not started:
            continue
        if role == "user" and not started:
            started = True
            continue
        if not started:
            return None
        if role == "assistant":
            parts = message.get("content")
            if pending or message.get("model") != model or not isinstance(parts, list):
                return None
            for part in parts:
                if not isinstance(part, dict):
                    return None
                if part.get("type") in ("text", "thinking"):
                    continue
                key, name = part.get("id"), part.get("name")
                if (part.get("type") != "toolCall" or name not in _TOOLS
                        or not isinstance(key, str) or not key or key in seen):
                    return None
                pending[key] = name
                seen.add(key)
            if not pending and index != len(messages) - 1:
                return None
        elif role == "toolResult":
            key, name, error = message.get("toolCallId"), message.get("toolName"), message.get("isError")
            if (not isinstance(key, str) or key not in pending or pending.pop(key) != name
                    or type(error) is not bool):
                return None
            counts[name] += 1
            counts["errors"] += int(error)
            counts["saved"] += int(not error and name in ("write", "edit"))
        else:
            return None
    if pending or messages[-1].get("role") != "assistant" or messages[-1].get("stopReason") != "stop":
        return None
    return tuple(counts.values())


def compact(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def project(body, stage, history):
    """Only compact exact PAW structures. Preserve the order and content of decisions."""
    if not isinstance(history, list) or not all(isinstance(x, str) for x in history):
        return body
    if stage == "tdd-tests":
        prefix, mark, tail = body.partition("<untrusted>\n")
        payload, end, guard = tail.partition("\n</untrusted>")
        if not mark or not end or guard:
            return body
        obj = json.loads(payload)
        if not isinstance(obj, dict) or obj.get("owner_answers") != history:
            return body
        text = prefix + prompts._fence(compact(obj).replace("<", "\\u003c"))
    elif stage == "impl":
        label = "\n\nSpec:\n"
        if body.count(label) != 1:
            return body
        start = body.index(label) + len(label)
        obj, end = json.JSONDecoder().raw_decode(body[start:])
        if not isinstance(obj, dict) or body[start:start+end] != json.dumps(obj, indent=2, ensure_ascii=False):
            return body
        text = body[:start] + compact(obj) + body[start+end:]
    else:
        return body
    return text if len(text.encode()) < len(body.encode()) else body


def source(path,key,repo):
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.3)) as db:
        row = db.execute("""SELECT thread_key,json_extract(checkpoint,'$.answers')
             FROM jobs j JOIN worker_tasks t ON j.job_id=substr(t.task_key,1,instr(t.task_key,':')-1)
             WHERE t.id=?""",(key,)).fetchone()
    if row and (match:=re.fullmatch("gh:"+re.escape(repo)+r"#([1-9]\d{0,8})",row[0])):
        return int(match[1]), json.loads(row[1] or "[]")


def write(home,repo,issue,stage,model,mode,old,new,usage=(None,None,None),counts=(None,None), *, tools=None):
    digest = None
    if mode == "sample":
        digest = hashlib.sha256(compact([repo,issue,stage,model,old,new]).encode()).hexdigest()
    if (home/FILE).is_symlink():
        return
    with closing(sqlite3.connect(home/FILE,timeout=1)) as db, db:
        db.execute(TABLE)
        row = db.execute("""INSERT OR IGNORE INTO samples(repo,issue,stage,model,mode,before_bytes,after_bytes,
                   input,output,cached,old_tokens,new_tokens,digest) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (repo,issue,stage,model,mode,len(old.encode()),len(new.encode()),*usage,*counts,digest))
        if mode == "live" and row.rowcount:
            _link(db, row.lastrowid)
            if (isinstance(tools, tuple) and len(tools) == len(_COUNTERS)
                    and all(type(v) is int and 0 <= v < 2**63 for v in tools)):
                try:
                    db.execute(_TOOL_TABLE)
                    db.execute("INSERT INTO worker_tools VALUES (?,?,?,?,?,?,?,?,?)", (row.lastrowid, *tools))
                except sqlite3.Error:
                    # A missing optional observation must not discard normal usage.
                    pass


def _link(db, sample_id):
    ctx, details = _current.get(), _session.get()
    if ctx and details:
        db.execute(SESSIONS)
        db.execute("""INSERT INTO worker_sessions(repo,issue,stage,model,task_hash,role,hinted,sample_id)
                      VALUES(?,?,?,?,?,?,?,?)""", (*ctx[1:5], ctx[6], *details, sample_id))


@contextmanager
def session(role, hinted):
    """Separate independent checks from generation, including failed calls without usage."""
    token = _session.set((role, int(hinted)))
    try:
        yield
    except Exception:
        ctx = _current.get()
        if ctx:
            path = ctx[0] / FILE
            try:
                if not path.is_symlink():
                    with closing(sqlite3.connect(path, timeout=1)) as db, db:
                        db.execute(TABLE)
                        _link(db, None)
            except (OSError, sqlite3.Error):
                pass
        raise
    finally:
        _session.reset(token)


def task_usage(home, repo):
    """Measured successful-session subtotals per queue task and role, in first-seen order."""
    path = home / FILE
    if not path.is_file() or path.is_symlink():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_sessions'").fetchone():
            return []
        db.row_factory = sqlite3.Row
        # Pre-upgrade homes have no counter table. Missing evidence on even one
        # attempt makes the task's tool totals unknown, independent of token usage.
        columns = [(r["name"], r["pk"]) for r in db.execute("PRAGMA table_info(worker_tools)")]
        # Only join a one-to-one table. Duplicate rows would inflate token totals.
        has_tools = columns == [("sample_id", 1), *((k, 0) for k in _COUNTERS)]
        join = "LEFT JOIN worker_tools t ON t.sample_id=s.id" if has_tools else ""
        fields = ", ".join(f"sum(t.{k}) AS {k}" for k in _COUNTERS) if has_tools else ""
        extra = f", count(t.sample_id)=count(*) AS observed, {fields}" if has_tools else ""
        rows = db.execute(f"""
            SELECT w.issue,w.stage,w.model,w.role,w.task_hash, sum(w.hinted) AS hinted,
                   count(s.id) AS sessions, count(*)-count(s.id) AS failures,
                   CASE WHEN count(s.input)=count(s.id) THEN sum(s.input) END AS input,
                   CASE WHEN count(s.output)=count(s.id) THEN sum(s.output) END AS output,
                   CASE WHEN count(s.cached)=count(s.id) THEN sum(s.cached) END AS cached {extra}
            FROM worker_sessions w LEFT JOIN samples s ON s.id=w.sample_id AND s.mode='live'
              AND s.repo=w.repo AND s.issue=w.issue AND s.stage=w.stage AND s.model=w.model
            {join}
            WHERE w.repo=? GROUP BY w.issue,w.stage,w.model,w.role,w.task_hash ORDER BY min(w.id)
        """, (repo,))
        report = [dict(row) for row in rows]
    for row in report:
        counters = {k: row.pop(k) for k in _COUNTERS} if has_tools else None
        row["tools"] = counters if row.pop("observed", False) else None
        a, b = row["input"], row["output"]
        row["total"] = None if a is None or b is None else a + b
        row["complete"] = not row["failures"] and row["total"] is not None
    return report


@contextmanager
def measure(queue, task, repo, model):
    context = None
    path = getattr(queue,"_db",None)
    if isinstance(path, Path):
        try:
            info = source(path,task["id"],repo)
            if info:
                issue,history = info
                task_hash = hashlib.sha256(str(task["id"]).encode()).hexdigest()
                context = (path.parent,repo,issue,task["stage"],model,history,task_hash)
        except (sqlite3.Error,ValueError,TypeError,KeyError,OSError):
            pass
    token = _current.set(context)
    try:
        yield
    finally:
        _current.reset(token)


def prepare(prompt):
    ctx = _current.get()
    if ctx:
        home,repo,issue,stage,model,history,_ = ctx
        try:
            return project(prompt,stage,history)
        except (ValueError,TypeError,KeyError,RecursionError):
            pass
    return prompt


def record(old,new,turns, *, messages=None):
    ctx = _current.get()
    if not ctx:
        return
    def total(key):
        if turns and all(type(t.get(key)) is int and t[key]>=0 for t in turns):
            return sum(t[key] for t in turns)
    try:
        details = _session.get()
        tools = (_tool_counts(messages, ctx[4])
                 if ctx[3] == "impl" and details and details[0] == "impl" else None)
        write(*ctx[:5], "live", old, new, tuple(total(k) for k in ("input", "output", "cacheRead")),
              tools=tools)
    except (OSError,sqlite3.Error,OverflowError):
        pass


def totals(home, repo):
    path = home/FILE
    if not path.is_file() or path.is_symlink():
        return []
    try:
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.2)) as db:
            return db.execute("""SELECT issue,mode,count(*),sum(before_bytes),sum(after_bytes),
                    sum(input),sum(output),sum(cached),sum(old_tokens),sum(new_tokens),count(input),count(cached)
                    FROM samples WHERE repo=? GROUP BY issue,mode ORDER BY issue""",(repo,)).fetchall()
    except sqlite3.Error:
        return []


def usage_groups(home, repo):
    """Summarize recorded task costs. Do not compare unlike cohorts or extrapolate losses."""
    groups = {}
    for row in task_usage(home, repo):
        attempts = row["sessions"] + row["failures"]
        navigation = ("none" if not row["hinted"] else
                      "hinted" if row["hinted"] == attempts else "mixed")
        key = row["issue"], row["stage"], row["model"], row["role"], navigation
        groups.setdefault(key, []).append(row)
    result = []
    for key, tasks in groups.items():
        group = dict(zip(("issue", "stage", "model", "role", "navigation"), key))
        group["tasks"] = len(tasks)
        group["incomplete_tasks"] = sum(not row["complete"] for row in tasks)
        for field in ("sessions", "failures", "input", "output", "total", "cached"):
            values = [row[field] for row in tasks]
            group[field] = None if None in values else sum(values)
        for field in ("input", "output", "total"):
            group[field + "_per_task"] = (None if group["incomplete_tasks"]
                                          else group[field] / len(tasks))
        group["tools"] = None
        if all(row["tools"] is not None for row in tasks):
            group["tools"] = {k: sum(row["tools"][k] for row in tasks) for k in _COUNTERS}
        result.append(group)
    return result

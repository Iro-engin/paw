"""DEV_VERIFYING -> COMPLETED: the merged change is live on dev and behaves as specified.

Order: the configured deployment is live -> sign-in token -> existing smoke
script -> per-change checks planned by a worker and executed here: GETs, page reads, and screen
cases of three kinds (normal / abnormal / boundary). Cases that write run last, on rows saved
beforehand, and dev is put back and compared with the saved rows before the job moves on.
"""

import json
import logging
import re
import time

from paw.effects import outbox

from paw.jobs.state import State
from paw.orchestrator import data_guard, prompts
from paw.orchestrator.job import JobView, ask_owner, asked, fresh, load, move, save
from paw.policy.engine import Action

log = logging.getLogger("paw.dev_verify")

DEPLOY_WAIT_S = 5400
MAX_PLAN_TRIES = 3        # a rejected plan is asked again with the reason, then the job stops


def needs_deploy(job: JobView, settings: dict) -> bool:
    # Older installations tracked backend/ changes. New configs can opt into any tree.
    prefixes = tuple(settings.get("deploy_paths", ("backend/",)))
    return any(p.startswith(prefixes) for p in job.data.get("paths", []))


def _smoke_gate(conn, ctx, repo: str) -> int | None:
    """The issue whose merge repairs the repo's smoke script, while it is still unmerged.
    The fixing job is merged by the time it reaches dev, so its own check runs the script first."""
    gate = ctx.repo_cfg.get(repo, {}).get("dev_verify", {}).get("smoke_after_issue")
    if gate is None:
        return None
    row = conn.execute("SELECT checkpoint FROM jobs WHERE thread_key = ?",
                       (f"gh:{repo}#{gate}",)).fetchone()
    merged = row is not None and "merged_at" in json.loads(row["checkpoint"] or "{}")
    return None if merged else gate


def dev_verifying(conn, ctx, job: JobView) -> None:
    repo, num = job.repo_issue
    env = ctx.dev[repo]
    settings = ctx.repo_cfg.get(repo, {}).get("dev_verify") or {}
    if needs_deploy(job, settings) and not job.data.get("live"):
        sha = ctx.github.merge_sha(repo, job.data["pr"])
        if not (sha and env.is_live(sha)):
            if time.time() - job.data.get("deployed_at", time.time()) > DEPLOY_WAIT_S:
                move(conn, job, State.BLOCKED, f"merge {sha} not live on dev after "
                     f"{DEPLOY_WAIT_S // 60} min (deploy cooldown skipped it?)")
            return
        job.data["live"] = True
        save(conn, job)

    token = env.token()
    if token is None:
        _ask_sign_in(conn, job, env)
        return

    if "smoke" not in job.data and (gate := _smoke_gate(conn, ctx, repo)):
        job.data["smoke"] = {"ok": True, "log": f"skipped: smoke script awaits #{gate}"}
        save(conn, job)
    smoke = job.data.get("smoke") or {}
    if not (smoke.get("ok") or smoke.get("known")):          # a failed smoke runs again on retry
        ok, log = env.smoke(token)
        job.data["smoke"] = {"ok": ok, "log": log[-2000:]}
        if not ok:
            fix = _file_smoke_fix(conn, ctx, job, repo, num, log)
            if fix:
                # The smoke covers the whole dev deployment; with its fix issue filed, this
                # change's own checks still decide (clear the holds).
                job.data["smoke"]["known"] = fix
                save(conn, job)
            else:
                move(conn, job, State.BLOCKED, "dev smoke failed after deploy")
                return
        save(conn, job)

    if job.data.get("dev_report") and THIN_GATE in job.data.get("approved", []):
        _finish(conn, ctx, job, repo, num)           # the owner accepted the thin check as it is
        return

    guard = job.data.get("data_guard")
    if guard and not guard.get("restored"):
        # A previous run could not put dev back: nothing else runs until it is.
        if _put_back(conn, job, env):
            _finish(conn, ctx, job, repo, num)
        return

    title, body = ctx.github.issue(repo, num)
    marker = _marker(job)
    tries = job.data.get("plan_tries", 0)
    task = ctx.agents.ensure_task(
        f"{job.id}:devcheck{fresh(job)}{asked(job, 'devcheck')}" + (f":t{tries}" if tries else ""), "paw-devcheck",
        f"dev check: {title}",
        prompts.with_owner_answers(
            prompts.dev_plan_body(job.data["spec"], job.data.get("paths", []), f"# {title}\n\n{body}",
                                  marker=marker, retry_reason=job.data.get("plan_reject")),
            job.data.get("answers")),
        workspace=job.data.get("worktree"))
    res = ctx.agents.result(task)
    if res.status == "pending":
        return
    if res.status == "asked":
        ask_owner(conn, job, res.output, role="devcheck")
        return
    last_try = tries + 1 >= MAX_PLAN_TRIES
    plan, why = (prompts.check_dev_plan(res.output, job.data.get("paths"), final=last_try)
                 if res.status == "done" else (None, None))
    if plan is None:
        if why and tries + 1 < MAX_PLAN_TRIES:
            job.data["plan_tries"] = tries + 1
            job.data["plan_reject"] = why
            save(conn, job)
            return
        move(conn, job, State.BLOCKED, f"dev check plan {res.status} without a usable plan"
             + (f": {why}" if why else ""))
        return
    job.data.pop("plan_reject", None)

    db = getattr(env, "db", None)
    writes = [f for f in plan["flows"] if f["writes"]]
    not_verifiable = list(plan["not_verifiable"])
    if writes and db is None:
        not_verifiable += [f"{f['name']} (書き込みの確認): dev DB の保存・復旧手段が未設定のため未実施"
                           for f in writes]
        writes = []
    if writes and _other_writer(conn, job):
        return                                       # one job writes to the shared dev at a time
    before = None
    if writes:
        plan["data"]["tables"], odd = data_guard.real_keys(db, plan["data"]["tables"])
        if odd:
            not_verifiable += [f"{f['name']} (書き込みの確認): {'、'.join(odd)} は主キーが 1 列でなく、"
                               "自動で元に戻せないため未実施" for f in writes]
            writes = []
    if writes:
        try:
            before = data_guard.snapshot(db, plan["data"]["tables"], marker)
        except Exception as e:  # noqa: BLE001 - a missing table or a wrong key is handled here
            if (col := _MISSING_COLUMN.search(str(e))) and tries + 1 < MAX_PLAN_TRIES:
                wrong = [t["table"] for t in plan["data"]["tables"] if t["key"] == col[1]]
                job.data["plan_tries"] = tries + 1
                job.data["plan_reject"] = (
                    f'data.tables key "{col[1]}" does not exist on {", ".join(wrong) or "a table"} '
                    "in the dev DB (psql: column does not exist). Use each table's real primary "
                    "key column; read the table's migration to find it.")
                save(conn, job)
                return
            gone = _MISSING_TABLE.search(str(e))
            if gone:
                logging.getLogger("paw.dev_verify").warning("dev DB has no table %s; write cases not run (job %s)",
                            gone[1], job.id[:8])
                not_verifiable += [f"{f['name']} (書き込みの確認): 共有の dev DB に表 {gone[1]} が無い"
                                   "ため未実施 (顧客専用の表)" for f in writes]
            elif "ERROR:" not in str(e):
                raise                                # not the plan's SQL (connection, auth ...)
            else:
                # Report candidate query errors as invalid test steps.
                msg = _psql_error(e)
                if tries + 1 < MAX_PLAN_TRIES:
                    job.data["plan_tries"] = tries + 1
                    job.data["plan_reject"] = (
                        f"saving the rows in data.tables failed in the dev DB: {msg}. Fix each "
                        "where so it runs on the real column types (read the table's migration).")
                    save(conn, job)
                    return
                logging.getLogger("paw.dev_verify").warning("dev DB snapshot failed; write cases not run (job %s): %s",
                            job.id[:8], msg)
                not_verifiable += [f"{f['name']} (書き込みの確認): 保存前の行を dev DB から読めず未実施"
                                   f" ({msg})" for f in writes]
            writes = []

    report = [_run_api(env, c, token) for c in plan["api"]]
    report += [_run_ui(env, c, job) for c in plan["ui"]]
    report += [_run_flow(env, f, job, marker) for f in plan["flows"] if not f["writes"]]
    if _never_reached_the_app(report):
        _ask_sign_in(conn, job, env)
        return
    job.data["dev_report"] = {"checks": report, "not_verifiable": not_verifiable}
    if writes:
        tables = plan["data"]["tables"]
        job.data["data_guard"] = {"marker": marker, "tables": tables,
                                  "before": before,
                                  "restored": False}
        save(conn, job)                              # the saved rows are on disk before any write
        try:
            report += [_run_flow(env, f, job, marker) for f in writes]
        finally:
            job.data["dev_report"]["checks"] = report
            save(conn, job)
            ok = _put_back(conn, job, env)
        if not ok:
            return
    _finish(conn, ctx, job, repo, num)


_MISSING_TABLE = re.compile(r'relation "(?:\w+\.)?(\w+)" does not exist')
_MISSING_COLUMN = re.compile(r'column t\.(\w+) does not exist')


def _psql_error(e: Exception) -> str:
    """The ERROR line psql printed, or the start of the message."""
    m = re.search(r"ERROR:\s*([^\n]+)", str(e))
    return (m[1] if m else str(e)).strip()[:200]


def _ask_sign_in(conn, job: JobView, env) -> None:
    # Open the dev screen in a visible window; the owner signs in there.
    # a sign-in redone in place needs no owner; the job retries on the next tick.
    opener = getattr(env, "open_for_sign_in", None)
    if opener and opener() is True:
        return
    move(conn, job, State.AUTH_REQUIRED, "dev のサインインが切れています。開いた dev の画面でサインインしてください")


KEEPALIVE_S = 300          # the app refreshes its ~1 h token only while it is used


def keep_signed_in(conn, ctx, now_ts: float | None = None) -> None:
    """Keep opted-in dev sessions active while their current sign-ins remain valid."""
    import time as _time
    from paw.store import repo as store
    now_ts = now_ts or _time.time()
    for repo_name, env in (ctx.dev or {}).items():
        key = f"dev_keepalive:{repo_name}"
        if now_ts - float(store.get_cursor(conn, key) or 0) < KEEPALIVE_S:
            continue
        store.set_cursor(conn, key, str(now_ts))
        busy = getattr(env, "sign_in_in_progress", None)
        if busy and busy():
            continue                                # never navigate the window the owner uses
        alive = getattr(env, "keepalive", None)
        if alive and not alive():
            log.warning("dev sign-in could not be kept alive for %s", repo_name)


_SIGN_IN_EVIDENCE = ("sign-in screen", "dropped to the sign-in screen")


def _never_reached_the_app(report) -> bool:
    """Identify browser results that did not reach the application."""
    return any(r["result"] != "pass" and (
        (r["kind"] == "ui" and not (r.get("evidence") or "").strip())
        or (r["kind"] == "flow" and (r.get("evidence") or "").strip() in _SIGN_IN_EVIDENCE))
        for r in report)


def _marker(job: JobView) -> str:
    n = job.data.get("fresh", 0)
    return f"paw-e2e-{job.id[:8]}" + (f"-{n}" if n else "")


def _other_writer(conn, job: JobView) -> bool:
    rows = conn.execute("SELECT checkpoint FROM jobs WHERE job_id != ? AND state NOT IN (?, ?) "
                        "AND checkpoint LIKE '%data_guard%'",
                        (job.id, State.COMPLETED, State.CANCELLED)).fetchall()
    for r in rows:
        g = json.loads(r["checkpoint"] or "{}").get("data_guard") or {}
        if g and not g.get("restored"):
            return True
    return False


def _put_back(conn, job: JobView, env) -> bool:
    guard = job.data["data_guard"]
    db = getattr(env, "db", None)
    ok, what = (False, "dev DB に接続できません") if db is None else data_guard.restore(db, guard)
    guard["restored"], guard["result"] = ok, what
    if not ok:
        job.data["gate"] = (f"dev のデータを元に戻せませんでした: {what}。対象: "
                            f"{', '.join(t['table'] for t in guard['tables'])}、目印 {guard['marker']}。"
                            "確認して承認すると、もう一度戻してから続けます")
        move(conn, job, State.HUMAN_REQUIRED, "dev のデータを元に戻せませんでした")
        return False
    save(conn, job)
    return True


# Require review when too many cases could not be verified.
THIN_GATE = "thin_dev_check"


def _finish(conn, ctx, job: JobView, repo: str, num: int) -> None:
    title, _ = ctx.github.issue(repo, num)
    rep = job.data["dev_report"]
    report, not_verifiable = rep["checks"], rep["not_verifiable"]
    if _never_reached_the_app(report):
        job.data.pop("dev_report", None)
        _ask_sign_in(conn, job, ctx.dev[repo])
        return
    failed = [r["name"] for r in report if r["result"] != "pass"]
    _report_on_issue(conn, ctx, job, repo, num, title, report, not_verifiable)
    if failed:
        closed = job.data.get("dev_fixes_closed") or []
        if len(closed) >= MAX_FIX_ROUNDS:
            move(conn, job, State.HUMAN_REQUIRED,
                 f"dev の確認が修正 {' / '.join(f'#{n}' for n in closed)} を close した後も失敗する: "
                 f"{', '.join(failed)}。 直し方か確認の中身を見直す判断が要る"[:300])
            return
        fix = _file_fix_issue(conn, ctx, job, repo, num, title, report)
        move(conn, job, State.BLOCKED, f"dev verification failed: {', '.join(failed)}"
             + (f"; fix issue {fix}" if fix else ""))
        return
    if len(report) < len(not_verifiable) and THIN_GATE not in job.data.get("approved", []):
        job.data["gate"] = THIN_GATE
        missing = " / ".join(not_verifiable)
        move(conn, job, State.HUMAN_REQUIRED,
             f"dev で確認できたのは {len(report)} 件、確認できなかったのが {len(not_verifiable)} 件で半分に"
             f"満たない。承認すると完了。確認できなかった項目: {missing}"[:300])
        return
    move(conn, job, State.COMPLETED, f"verified on dev: {len(report)} checks passed, "
         f"{len(not_verifiable)} not verifiable")


def _run_api(env, c: dict, token: str) -> dict:
    status, body = env.get(c["path"], token)
    ok = status == c["expect_status"] and (c["expect_contains"] is None
                                           or c["expect_contains"] in body)
    return {"name": c["name"], "kind": "api", "path": c["path"], "status": status,
            "result": "pass" if ok else "fail", "evidence": body[:300]}


# A server error page means the browser did not reach the app.
_ERROR_PAGE = re.compile(r"^\s*(?:(?:400|403|404|500|502|503|504)\b[^\n]{0,40}"
                         r"(?:Not Found|Forbidden|Bad Request|Error|Bad Gateway|Unavailable|Time-?out)"
                         r"|:\(\s*Application Error)", re.I)


def _run_ui(env, c: dict, job: JobView) -> dict:
    shot = f"{job.id[:8]}-{c['name']}.png"
    text = env.page(c["path"], shot)
    want = c.get("expect_text")
    ok = bool(text.strip()) and not _ERROR_PAGE.match(text) and (want is None or want in text)
    return {"name": c["name"], "kind": "ui", "path": c["path"], "screenshot": shot,
            "result": "pass" if ok else "fail", "evidence": text[:300]}


def _with_marker(v, marker: str):
    if isinstance(v, str):
        return v.replace("{marker}", marker)
    if isinstance(v, dict):
        return {k: _with_marker(x, marker) for k, x in v.items()}
    return v


def _run_flow(env, f: dict, job: JobView, marker: str) -> dict:
    shot = f"{job.id[:8]}-{f['name']}.png"
    steps = [_with_marker(st, marker) for st in f["steps"]]
    r = env.flow(steps, shot)
    return {"name": f["name"], "kind": "flow", "case": f.get("kind", "normal"), "steps": steps,
            "screenshot": r["screenshot"], "failed_step": r.get("failed_step"),
            "result": r["result"], "evidence": r["evidence"]}


def _table(report) -> str:
    rows = ["| 確認 | 種類 | 結果 | 補足 |", "|---|---|---|---|"]
    for r in report:
        note = r.get("path") or ""
        kind = r["kind"]
        if kind == "flow":
            kind = f"画面操作 ({prompts.KIND_JA.get(r.get('case'), '正常系')})"
            note = " → ".join(f"{k}: {_step_text(v)}" for st in r["steps"] for k, v in st.items())
            if r["result"] != "pass":
                note += f" (step {r['failed_step'] + 1} で失敗)"
        rows.append(f"| {r['name']} | {kind} | {'成功' if r['result'] == 'pass' else '失敗'} "
                    f"| {note.replace('|', '/')[:200]} |")
    return "\n".join(rows)


def _step_text(v) -> str:
    if not isinstance(v, dict):
        return str(v)
    if "times" in v:
        return f"{v['label']} に「{v['repeat']}」を {v['times']} 文字"
    return f"{v['label']} = {v.get('value', v.get('option'))}"


def _data_note(job: JobView) -> list[str]:
    g = job.data.get("data_guard")
    if not g:
        return []
    lines = [f"- {t['table']}: {t['why']}" for t in g["tables"]]
    return [f"書き込みの確認で触る dev のデータ (目印 `{g['marker']}`、テスト前に保存し、終了後に元に戻す):\n"
            + "\n".join(lines) + f"\n\n結果: {g.get('result', '未実施')}"]


def _report_on_issue(conn, ctx, job, repo, num, title, report, not_verifiable) -> None:
    if "comment_issue" not in ctx.remotes:
        return
    failed = [r for r in report if r["result"] != "pass"]
    head = (f"dev での動作確認: **{len(failed)} 件失敗**" if failed
            else f"dev での動作確認: **{len(report)} 件すべて成功**")
    body = "\n\n".join([f"<!-- paw:devcheck {job.id[:8]} -->", head, _table(report)]
                        + (["確認できなかった項目 (shared dev では書き込みをしない等):\n"
                            + "\n".join(f"- {n}" for n in not_verifiable)] if not_verifiable else [])
                        + _data_note(job)
                        + ["スクリーンショットは paw ダッシュボードにあります。"])
    outbox.execute(conn, job.id, f"{job.id}:devreport", "comment_issue", repo,
                   json.dumps({"issue": num, "body": body}, ensure_ascii=False),
                   ctx.remotes["comment_issue"], ctx.policy.decide(Action("comment_issue", repo, [])))


# Limit repeat follow-up issues before asking the owner.
MAX_FIX_ROUNDS = 3


def _file_fix_issue(conn, ctx, job, repo, num, title, report) -> str | None:
    if "create_issue" not in ctx.remotes:
        return None
    failed = [r for r in report if r["result"] != "pass"]
    closed = job.data.get("dev_fixes_closed") or []
    after = (f"前回の修正 #{closed[-1]} を close した後も、 dev の確認が失敗しています "
             "(=前回の修正では直っていない、 または別の原因)。\n\n") if closed else ""
    body = (after + f"親: #{num}\n\n#{num} を merge した後、dev での動作確認で次が失敗しました。"
            "原因を調べて直してください (テストだけでなく、dev の画面で同じ操作が通ることを受け入れ条件とする)。"
            f"\n\n{_table(failed)}\n\n"
            + "\n".join(f"- {r['name']}: {(r.get('evidence') or '')[:300]}" for r in failed))
    key = f"{job.id}:devfix" + (f":{len(closed)}" if closed else "")
    return outbox.execute(conn, job.id, key, "create_issue", repo, json.dumps(
        {"title": f"【dev 確認失敗】#{num} {title}"[:120], "body": body, "assignee": ctx.me,
         "marker": f"<!-- paw:devfix {job.id[:8]} -->", "parent": num}, ensure_ascii=False),
        ctx.remotes["create_issue"], ctx.policy.decide(Action("create_issue", repo, [])))


def _file_smoke_fix(conn, ctx, job, repo, num, log: str) -> str | None:
    """The smoke script checks the whole dev deployment, not one change: one fix issue per set of
    failing checks, shared by every job that hits it (found again by its marker)."""
    failed = sorted(set(re.findall(r"❌ (\S+?):", log))) or ["smoke"]
    if "comment_issue" in ctx.remotes:
        outbox.execute(conn, job.id, f"{job.id}:smokereport", "comment_issue", repo, json.dumps(
            {"issue": num, "body": f"<!-- paw:devsmoke {job.id[:8]} -->\n\nmerge 後の dev の smoke で "
             f"{len(failed)} 件失敗: {', '.join(failed)}\n\n```\n{log[-1500:]}\n```"},
            ensure_ascii=False), ctx.remotes["comment_issue"],
            ctx.policy.decide(Action("comment_issue", repo, [])))
    if "create_issue" not in ctx.remotes:
        return None
    key = "-".join(failed)[:80]
    return outbox.execute(conn, job.id, f"{job.id}:smokefix", "create_issue", repo, json.dumps({
        "title": f"【dev smoke 失敗】{', '.join(failed)}"[:120],
        "body": "設定された dev の smoke テストで次が失敗しています。"
                "スクリプト側の誤り (route・必須の query) か、API 側の不具合かを切り分けて直してください。"
                f"\n\n最初に見つけたのは #{num} の merge 後の確認です。\n\n```\n{log[-1500:]}\n```",
        "assignee": ctx.me, "marker": f"<!-- paw:smokefix {key} -->"}, ensure_ascii=False),
        ctx.remotes["create_issue"], ctx.policy.decide(Action("create_issue", repo, [])))


def resume_signed_in(conn, ctx) -> None:
    """AUTH_REQUIRED dev jobs go back to work as soon as the sign-in is valid again."""
    rows = conn.execute("SELECT job_id FROM jobs WHERE state = ? AND resume_state = ?",
                        (State.AUTH_REQUIRED, State.DEV_VERIFYING)).fetchall()
    for r in rows:
        job = load(conn, r["job_id"])
        env = ctx.dev.get(job.repo_issue[0]) if job.repo_issue else None
        busy = getattr(env, "sign_in_in_progress", None)
        if env is None or (busy and busy()):
            continue                                # never navigate the window the owner uses
        if env.token() is not None:
            move(conn, job, State.DEV_VERIFYING, "dev sign-in is valid again")

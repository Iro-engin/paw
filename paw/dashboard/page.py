"""Mobile-first HTML for the dashboard model. Every outside string is escaped."""

from datetime import datetime
from html import escape

from paw.dashboard.model import JST

_CSS = """
:root{--bg:#f6f7f9;--card:#fff;--fg:#1b1f24;--mute:#6a737d;--line:#e3e6ea;
--ok:#1a7f37;--warn:#bf8700;--bad:#cf222e;--acc:#0969da;color-scheme:light}
@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--card:#161b22;--fg:#e6edf3;
--mute:#8b949e;--line:#30363d;--ok:#3fb950;--warn:#d29922;--bad:#f85149;--acc:#58a6ff;color-scheme:dark}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.5 -apple-system,BlinkMacSystemFont,"Hiragino Sans",sans-serif}
main{max-width:760px;margin:0 auto;padding:12px 16px 40px}
a{color:var(--acc);text-decoration:none}
.hero{border-radius:14px;padding:16px;color:#fff;margin-bottom:12px}
.hero,.kid{overflow-wrap:anywhere}
.hero.ok{background:var(--ok)}.hero.bad{background:var(--bad)}
.hero b{font-size:20px;display:block}.hero small{opacity:.9}
.grid{display:grid;grid-template-columns:repeat(5,1fr);gap:8px;margin-bottom:12px}
@media (max-width:480px){.grid{grid-template-columns:repeat(3,1fr)}}
.n{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:10px;text-align:center}
.n b{display:block;font-size:26px}.n span{color:var(--mute);font-size:12px}
.n.hot{border-color:var(--warn)}.n.hot b{color:var(--warn)}
section{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-bottom:12px}
h2{font-size:15px;margin:0 0 8px}
.row{border-top:1px solid var(--line);padding:8px 0}.row:first-of-type{border-top:0}
.t{font-weight:600;overflow-wrap:anywhere}.m{color:var(--mute);font-size:13px;overflow-wrap:anywhere}
.chip{display:inline-block;font-size:12px;padding:1px 8px;border-radius:999px;
border:1px solid var(--line);margin-right:6px;white-space:nowrap}
.chip.warn{border-color:var(--warn);color:var(--warn)}.chip.ok{border-color:var(--ok);color:var(--ok)}
.chip.unknown{border-color:var(--acc);color:var(--acc)}
.chip.bad{border-color:var(--bad);color:var(--bad)}
ul.q{overflow-wrap:anywhere;margin:4px 0 0;padding-left:18px;font-size:13px}
details summary{cursor:pointer;list-style:none}details summary::-webkit-details-marker{display:none}
.bar{height:6px;background:var(--line);border-radius:3px;overflow:hidden;margin:6px 0}
.bar i{display:block;height:100%;background:var(--ok)}
.kid{padding:6px 0 6px 10px;border-left:2px solid var(--line);margin-left:2px}
footer{color:var(--mute);font-size:12px;text-align:center}
@keyframes flash{from{background:var(--warn);color:#fff}to{background:var(--card)}}
.n.flash{animation:flash 2.5s ease-out}#conn{color:var(--bad)}
"""

_JS = """
const EVERY = 10000; let at = Date.now(), busy = false;
const snapshot = () => document.querySelector('#live [data-snapshot]')?.dataset.snapshot;
const nums = root => Object.fromEntries([...root.querySelectorAll('[data-k]')]
  .map(e => [e.dataset.k, e.querySelector('b').textContent]));
async function pull() {
  if (busy) return;
  busy = true;
  const live = document.getElementById('live'), conn = document.getElementById('conn');
  try {
    const r = await fetch('main', {cache: 'no-store', signal: AbortSignal.timeout(EVERY)});
    if (!r.ok) throw new Error(r.status);
    const html = await r.text();
    const open = [...live.querySelectorAll('details[open]')].map(d => d.dataset.p);
    const before = nums(live), stamp = snapshot();
    live.innerHTML = html;
    for (const p of open) {
      const d = live.querySelector('details[data-p="' + CSS.escape(p) + '"]');
      if (d) d.open = true;
    }
    for (const [k, v] of Object.entries(nums(live))) {
      if (before[k] !== undefined && before[k] !== v)
        live.querySelector('[data-k="' + k + '"]').classList.add('flash');
    }
    if (stamp !== snapshot()) at = Date.now();
    conn.textContent = Date.now() - at >= 3 * EVERY ? ' · 更新が途絶えています' : '';
  } catch (e) { conn.textContent = ' · 接続が切れています (再試行中)'; }
  finally { busy = false; }
}
setInterval(pull, EVERY);
setInterval(() => {
  document.getElementById('ago').textContent = Math.round((Date.now() - at) / 1000) + ' 秒前';
}, 1000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) pull(); });
"""

_CHIP = {"COMPLETED": "ok", "HUMAN_REQUIRED": "warn", "AUTH_REQUIRED": "warn",
         "BLOCKED": "bad", "FAILED": "bad", "CANCELLED": ""}


def _e(v) -> str:
    return escape("" if v is None else str(v))


def _link(text, url) -> str:
    return f'<a href="{_e(url)}">{_e(text)}</a>' if isinstance(url, str) and url.startswith(("https://", "http://")) else _e(text)


def _chip(state, label) -> str:
    return f'<span class="chip {_CHIP.get(state, "")}">{_e(label)}</span>'


_PHASE = {"claimed": "取得済み", "working": "作業中", "tool": "ツール実行", "subagent": "サブエージェントの活動",
          "finishing": "結果を処理中"}

_AGENT_STATE = {"queued": "起動待ち", "running": "作業中", "completed": "完了",
                "failed": "失敗", "stopped": "停止"}


def _worker_rows(workers) -> str:
    out = []
    for worker in workers:
        phase = _PHASE.get(worker["phase"]) or ("取得待ち" if worker["state"] == "queued" else "担当中")
        count = worker["event_count"]
        activity = f" · イベント {count} 件（最終報告 {_t_jst(worker['updated_at'])}）" if count else ""
        agents = "".join(f"<li>サブエージェント {i} · {_AGENT_STATE[state]}</li>"
                         for i, state in enumerate(worker.get("agent_states", []), 1)
                         if state in _AGENT_STATE)
        children = f"<ul>{agents}</ul>" if agents else ""
        out.append(f'<li>{_e(worker["profile"])} · {_e(phase)}{activity}{children}</li>')
    return f'<ul class="q">{"".join(out)}</ul>' if out else ""


def _t_jst(value) -> str:
    return datetime.fromisoformat(value).astimezone(JST).strftime("%H:%M:%S")


def _job_row(i, detail=True) -> str:
    head = _link(f"#{i['number']} {i['title']}" if i["number"] else i["title"], i["url"])
    if not i.get("repo"):
        head = "外部タスク"
    extra = []
    if i.get("pr_url"):
        extra.append(_link("PR", i["pr_url"]))
    if detail:
        if i.get("repo"):
            extra.append(_e(i["repo"]))
        extra.append(f"更新 {_t_jst(i['updated'])}" if i.get("updated") else "更新時刻不明")
        if i.get("repo") and i.get("spec_summary"):
            extra.append(_e(i["spec_summary"]))
    # Keep questions, raw status reasons and actions in the owner inbox.
    return (f'<div class="row"><div>{_chip(i["state"], i["auto_wait"] or i["state_ja"])}'
            f'<span class="m">{_e(i["job"])}</span></div><div class="t">{head}</div>'
            f'<div class="m">{" · ".join(extra)}</div>'
            f'{_worker_rows(i.get("workers", []))}</div>')


def _section(title, rows, empty) -> str:
    body = "".join(rows) or f'<div class="m">{_e(empty)}</div>'
    return f"<section><h2>{_e(title)}</h2>{body}</section>"


def _diagnostic_row(item):
    times = [f'最終稼働 {_e(item["heartbeat"] or "不明")}', f'実質進捗 {_e(item["progress"] or "不明")}']
    if item["wait"] is not None:
        times.append(f'待機 {_e(item["wait"])}秒')
    if item["retry"]:
        times.append(f'再試行予定 {_e(item["retry"])}')
    return (f'<div class="row"><span class="chip {_e(item["tone"])}">{_e(item["label"])}</span> '
            f'{_e(item["issue"])} · {_e(item["stage"])} · {_e(item["reason"])}'
            f'<div class="m">{"<br>".join(times)}</div></div>')


def _working(groups) -> str:
    out = []
    for g in groups:
        head = (f'<div class="m" style="margin-top:8px">親 {_link(f"#{g["number"]} {g["title"]}", g["url"])}'
                f' · {g["done"]} / {g["total"]} 完了</div>') if g["number"] else \
            '<div class="m" style="margin-top:8px">親 issue なし</div>'
        out.append(head)
        out.extend(_job_row(i) for i in g["items"])
    return "".join(out)


def _parent(p) -> str:
    pct = int(100 * p["done"] / p["total"]) if p["total"] else 0
    kids = "".join(
        f'<div class="kid">{_chip(c["job_state"] or "", c["label"])}'
        f'{_link(f"#{c["number"]} {c["title"]}", c["url"])}</div>' for c in p["children"])
    hidden = p.get("hidden_done")
    if hidden:
        kids += f'<div class="kid m">完了 {hidden} 件 (閉じた子 issue は表示しない)</div>'
    return (f'<div class="row"><details data-p="{_e(p["repo"])}#{p["number"]}"><summary><div class="t">'
            f'{_link(f"#{p["number"]} {p["title"]}", p["url"])}</div>'
            f'<div class="bar"><i style="width:{pct}%"></i></div>'
            f'<div class="m">{p["done"]} / {p["total"]} 完了 · タップで子 issue</div></summary>'
            f"{kids}</details></div>")


def render_main(m: dict) -> str:
    """Render the main dashboard view for mobile."""
    st, c, h = m["status"], m["counts"], m["health"]
    hero = ("ok", "正常に動いています", "paw が 5 分ごとに見回っています") if st["ok"] else \
        ("bad", "要確認", " / ".join(st["problems"]))
    waiting = m["waiting"]
    active = sum(len(g["items"]) for g in m["active_groups"])
    nums = [("判断待ち", "decide", c["decide"], c["decide"] > 0),
            ("作業中", "working", active, False),
            ("保留", "held", len(waiting), False),
            ("順番待ち", "queued", c["queued"], False),
            ("今日の merge", "merged_today", c["merged_today"], False)]
    grid = "".join(f'<div class="n{" hot" if hot else ""}" data-k="{key}"><b>{v}</b>'
                   f'<span>{_e(k)}</span></div>' for k, key, v, hot in nums)
    parts = [
        f'<div class="hero {hero[0]}"><b>{_e(hero[1])}</b><small>{_e(hero[2])}</small></div>',
        f'<div class="m" data-snapshot="{_e(m["snapshot"])}">最終更新 {m["now"]}</div>',
        f'<div class="grid">{grid}</div>',
        _section(f"あなたの判断待ち ({c['decide']})", [_job_row(i) for i in m["decide"]],
                 "ありません。待っているものは無いので放っておいて大丈夫です。"),
        _section("稼働診断（日本時間）", [_diagnostic_row(i) for i in m["diagnostics"] or []],
                 "対象なし" if m["diagnostics"] is not None else "診断を取得できません")
        if "diagnostics" in m else "",
        _section(f"いま作業中 ({active})", [_working(m["active_groups"])] if active else [],
                 "作業中のものはありません。"),
        _section(f"保留 ({len(waiting)}) — 自動待機",
                 [_job_row(i) for i in waiting], "保留中のものはありません。"),
        _section("親 issue → 子 issue", [_parent(p) for p in m["parents"]], "親子関係のある issue はありません。"),
        _section("最近の完了・取り下げ", [_job_row(i, detail=False) for i in m["recent"]], "まだありません。"),
    ]
    parts.append(f'<footer>データ {m["now"]} · 見回り {_e(h.get("cron_last") or "-")[11:16]} · '
                 f'担当中のタスク {_e(h.get("workers_running", 0))}</footer>')
    return "".join(parts)


def render(m: dict, inbox=False) -> str:
    nav = '<nav><a href="/inbox">確認トレイを開く</a></nav>' if inbox else ""
    return ('<!doctype html><html lang="ja"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
            f"<title>paw</title><style>{_CSS}</style></head><body><main>{nav}"
            f'<div id="live">{render_main(m)}</div>'
            '<footer>最終更新 <span id="ago">0 秒前</span><span id="conn"></span>'
            ' · 10 秒ごとに自動で更新</footer>'
            f"</main><script>{_JS}</script></body></html>")

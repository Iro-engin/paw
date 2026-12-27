"""Swipe cards and equivalent buttons for pending owner decisions."""

import re

from paw.dashboard.page import _CSS, _e

_STYLE = """
nav{margin:12px 0}h1{font-size:26px;margin:20px 0 8px}
.stack{margin-top:18px}.card{padding:0;overflow:hidden;will-change:transform}
.grip{touch-action:pan-y;cursor:grab;padding:18px;overflow-wrap:anywhere;min-height:150px}
.grip:active{cursor:grabbing}.grip p{white-space:pre-wrap}.suggestion{border-left:3px solid var(--acc);padding-left:10px}
.card footer{padding:0 18px 16px;text-align:left}.actions{display:flex;gap:8px;flex-wrap:wrap}
button,input,textarea{font:inherit}button{cursor:pointer;min-height:44px;padding:6px 12px;color:var(--fg);
background:var(--card);border:1px solid var(--line);border-radius:8px}
button[data-action=recommended]{background:var(--acc);color:var(--card)}
button[data-action=reject]{color:var(--bad)}textarea,input{padding:8px;border:1px solid var(--line);
border-radius:8px;color:var(--fg);background:var(--bg)}textarea{width:100%;resize:vertical;margin:6px 0}
#status{min-height:1.5em;color:var(--mute)}#token{max-width:100%}
"""

_SCRIPT = """
const cards = document.querySelector('#cards'), status = document.querySelector('#status');
const token = document.querySelector('#token'), count = document.querySelector('#count');
const syncNotice = document.querySelector('#sync');
let busy = false, drag = null, polling = false, revision = 0;
let rendered = cards.innerHTML;

function front() {
  const all = [...cards.querySelectorAll('.card')];
  all.forEach((card, i) => { card.hidden = i !== 0; });
  count.textContent = all.length ? `残り ${all.length} 件` : '確認待ちのカードはありません';
}
function editing() {
  return [...cards.querySelectorAll('.card')].some(card => {
    const field = card.querySelector('textarea');
    return !card.hidden && (field === document.activeElement || field.value !== '');
  });
}
async function refresh(clearStatus = true, automatic = false) {
  if (busy || drag || (automatic && (polling || editing()))) return;
  // A background read must never prevent a tap or overwrite a newer action.
  if (automatic) polling = true;
  else { busy = true; revision++; }
  const started = revision;
  try {
    const reply = await fetch('/inbox/cards', {cache: 'no-store', signal: AbortSignal.timeout(10000)});
    if (!reply.ok) throw new Error();
    const markup = await reply.text();
    if (started !== revision) return;
    syncNotice.textContent = '';
    if (automatic) {
      if (drag || editing()) return;
      // Compare browser-serialized snapshots before local edits (e.g. opening a panel).
      const incoming = document.createElement('template');
      incoming.innerHTML = markup;
      if (incoming.innerHTML === rendered) return;
    }
    // Keep drafts in memory only and never carry them to another revision.
    const drafts = new Map([...cards.querySelectorAll('.card')].map(c =>
      [JSON.stringify([c.dataset.job, c.dataset.version]), c.querySelector('textarea').value]));
    cards.innerHTML = markup;
    rendered = cards.innerHTML;
    for (const card of cards.querySelectorAll('.card')) {
      const draft = drafts.get(JSON.stringify([card.dataset.job, card.dataset.version]));
      if (draft) {
        card.querySelector('textarea').value = draft;
        card.querySelector('.manual').hidden = false;
      }
    }
    if (clearStatus) status.textContent = '';
    front();
  } catch {
    if (started === revision) syncNotice.textContent = '確認トレイを更新できませんでした';
  } finally {
    if (automatic) polling = false;
    else busy = false;
  }
}
function options(card) {
  card.querySelector('.manual').hidden = false;
  card.querySelector('textarea').focus();
}
async function decide(card, action) {
  if (busy) return;
  if (action === 'options') { options(card); return; }
  if (action === 'recommended' && card.dataset.suggested === 'false') {
    status.textContent = '推奨案がありません。承認操作には専用ボタンを使ってください';
    options(card);
    return;
  }
  const answer = card.querySelector('textarea');
  if (action === 'answer' && !answer.value.trim()) {
    status.textContent = '回答または進め方を入力してください';
    options(card);
    return;
  }
  if (action === 'approve_gate' && !window.confirm(card.querySelector('.operation').textContent + '。承認しますか？')) return;
  if (action === 'reject' && !window.confirm('このジョブと実行中・待機中の作業を取り消します。GitHub の Issue と PR は閉じません。却下しますか？')) return;
  if (!token.value.trim()) {
    status.textContent = '操作キーを入力してください';
    token.focus();
    return;
  }
  busy = true;
  revision++;
  // A successful response removes the card. Don't accept edits absent from the request.
  answer.readOnly = true;
  status.textContent = '送信中…';
  try {
    const reply = await fetch('/inbox/decision', {
      method: 'POST', headers: {'Authorization': 'Bearer ' + token.value.trim(),
        'Content-Type': 'application/json'},
      body: JSON.stringify({job_id: card.dataset.job, version: Number(card.dataset.version),
        action, answer: action === 'recommended' || action === 'approve_gate' ? '' : answer.value})
    });
    if (reply.ok) {
      card.remove();
      front();
      if (action === 'answer' && card.dataset.gate === 'true') {
        status.textContent = '追加指示を保存しました。承認待ちです。';
      } else {
        status.textContent = action === 'reject' ? 'ジョブを却下しました' : '判断を保存しました';
      }
    } else if (reply.status === 409) {
      card.remove();
      front();
      status.textContent = '他の端末などで更新・解決済みです。この操作は反映されていません。';
    } else {
      status.textContent = reply.status === 403 ? '操作キーまたは接続先を確認してください' : '判断を保存できませんでした';
    }
  } catch {
    status.textContent = '通信失敗。保存結果は不明です。再送せず最新状態を確認してください。';
  } finally {
    busy = false;
    await refresh(false);
    answer.readOnly = false;
  }
}
cards.addEventListener('click', event => {
  const button = event.target.closest('button[data-action]');
  if (button) decide(button.closest('.card'), button.dataset.action);
});
cards.addEventListener('pointerdown', event => {
  const grip = event.target.closest('.grip');
  if (!grip || busy || drag || event.button !== 0 || !event.isPrimary) return;
  drag = {grip, card: grip.closest('.card'), id: event.pointerId, x: event.clientX, y: event.clientY};
  grip.setPointerCapture(event.pointerId);
});
cards.addEventListener('pointermove', event => {
  if (!drag || event.pointerId !== drag.id) return;
  const dx = event.clientX - drag.x, dy = event.clientY - drag.y;
  if (Math.abs(dx) > Math.abs(dy)) drag.card.style.transform = `translateX(${dx}px)`;
});
function end(event) {
  if (!drag || event.pointerId !== drag.id) return;
  const {card, x, y} = drag;
  drag = null;
  card.style.transform = '';
  const dx = event.clientX - x, dy = event.clientY - y;
  if (event.type === 'pointerup' && Math.abs(dx) >= 75 && Math.abs(dx) > 1.2 * Math.abs(dy)) {
    decide(card, dx > 0 ? 'recommended' : 'options');
  }
}
cards.addEventListener('pointerup', end);
cards.addEventListener('pointercancel', end);
cards.addEventListener('lostpointercapture', end);
document.querySelector('#refresh').addEventListener('click', () => refresh());
setInterval(() => refresh(false, true), 10000);
front();
"""


def cards(model) -> str:
    items, notices = [], []
    for item in model["decide"] if model else ():
        if item["state"] == "HUMAN_REQUIRED" and (item.get("questions") or item.get("gate")):
            items.append(item)
        else:
            # Inbox HTML can be read before the operation key is supplied.
            # Keep diagnostics on the local host. Never make a stopped job actionable.
            prefix = item["job"]
            command = f"paw show {prefix}" if re.fullmatch(r"[0-9a-f]{8}", prefix) else "paw show JOB_ID"
            notices.append(f'<li>{_e(item["state_ja"])} · {_e(prefix)} · <code>{command}</code></li>')
    output = []
    for index, item in enumerate(items):
        question = "".join(f"<li>{_e(q)}</li>" for q in (item.get("questions") or []))
        suggested = item["recommendation"]
        proposal = (f'<p class="suggestion"><b>推奨対応</b><br>{_e(suggested[0])}</p>' if suggested else "")
        right = '<button type="button" data-action="recommended">表示した提案を承認 →</button>' if suggested else ""
        if operation := item.get("explicit_proposal"):
            proposal = f'<p class="operation">{_e(operation)}</p>'
            right = '<button type="button" data-action="approve_gate">内容を確認して承認</button>'
        gate = f'<p class="m">{_e(item["gate"])}</p>' if item.get("gate") else ""
        submit = "追加指示を保存（承認しない）" if gate else "入力して進める"
        summary = f'<p>{_e(item["spec_summary"])}</p>' if item.get("spec_summary") else ""
        why = item.get("why") or ""
        if question and (why.startswith("worker からの質問:") or why.endswith(" open questions")):
            why = ""
        context = f"<p>{_e(why)}</p>" if why else ""
        target = f'{item["repo"]}#{item["number"]}' if item.get("number") else item["job"]
        output.append(
            f'<section class="card"{" hidden" if index else ""} data-job="{_e(item["job_id"])}" data-gate="{str(bool(gate)).lower()}" '
            f'data-version="{_e(item["version"])}" data-suggested="{str(bool(suggested)).lower()}">'
            f'<div class="grip"><div class="m">{_e(target)}</div><h2>{_e(item["title"])}</h2>{gate}{summary}'
            f'{context}{f"<ul>{question}</ul>" if question else ""}{proposal}</div>'
            '<footer><div class="actions"><button type="button" data-action="options">← 入力・却下</button>'
            f'{right}</div><div class="manual" hidden><label>回答・指示・却下理由'
            '<textarea rows="4" maxlength="4000"></textarea></label>'
            '<p class="m">入力中は自動更新を保留します。手動更新で対象や版が変わると下書きは引き継がれません。</p>'
            '<div class="actions">'
            f'<button type="button" data-action="answer">{submit}</button>'
            '<button type="button" data-action="reject">ジョブを却下</button>'
            '</div></div></footer></section>')
    if notices:
        output.append('<section><h2>ローカルで停止理由を確認</h2>'
                      '<p class="m">ワーカーと同じホームで次のコマンドを実行し、why を確認します。'
                      '別のホームを指定する場合は paw --home HOME show JOB_ID を使います。</p>'
                      f'<ul class="q">{"".join(notices)}</ul></section>')
    return "".join(output)


def render(model) -> str:
    return ('<!doctype html><html lang="ja"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>確認トレイ · paw</title><style>{_CSS}{_STYLE}</style></head><body><main>'
            '<nav><a href="/">進捗に戻る</a></nav><h1>確認トレイ</h1>'
            '<p class="m">左で入力・却下、右で推奨対応を採用します。確認が必要な操作はボタンを使います。</p>'
            '<label>操作キー <input id="token" type="password" autocomplete="off" maxlength="128"></label>'
            ' <button id="refresh" type="button">更新</button>'
            '<p id="status" aria-live="polite"></p><span id="sync" role="status"></span><p id="count" class="m" aria-live="polite"></p>'
            f'<div id="cards" class="stack">{cards(model)}</div></main><script>{_SCRIPT}</script></body></html>')

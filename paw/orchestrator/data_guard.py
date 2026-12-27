"""Save the rows a dev test may touch and verify their restoration afterwards."""

import json

MAX_RESTORE_ROWS = 50
# Set to now() by DB triggers on every UPDATE (trg_*_updated_at), so a restored row cannot match it.
TOUCHED = ("updated_at",)


def _core(row: dict) -> dict:
    return {k: v for k, v in row.items() if k not in TOUCHED}


def same(before: list[dict], after: list[dict]) -> bool:
    return [_core(r) for r in before] == [_core(r) for r in after]


def render(text: str, marker: str) -> str:
    return text.replace("{marker}", marker.replace("'", "''"))


def _lit(v) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def _quoted_json(row: dict) -> str:
    body = json.dumps(row, ensure_ascii=False)
    tag, n = "$paw$", 0
    while tag in body:
        n += 1
        tag = f"$paw{n}$"
    return f"{tag}{body}{tag}"


def restore_sql(table: str, key: str, before: list[dict], after: list[dict]) -> list[str]:
    b = {str(r[key]): r for r in before}
    a = {str(r[key]): r for r in after}
    where = lambda k: f"WHERE \"{key}\"::text = {_lit(k)}"   # noqa: E731
    stmts = [f"DELETE FROM {table} {where(k)}" for k in a if k not in b]
    stmts += [f"INSERT INTO {table} SELECT * FROM json_populate_record(NULL::{table}, "
              f"{_quoted_json(r)})" for k, r in b.items() if k not in a]
    for k, r in b.items():
        if k in a and _core(a[k]) != _core(r):
            cols = ", ".join(f'"{c}"' for c in r if c != key)
            stmts.append(f"UPDATE {table} SET ({cols}) = (SELECT {cols} FROM json_populate_record("
                         f"NULL::{table}, {_quoted_json(r)})) {where(k)}")
    return stmts


def real_keys(db, tables: list[dict]) -> tuple[list[dict], list[str]]:
    """Key each table on its primary key as the dev DB defines it (the plan's guess was wrong for
    a table keyed by an external identifier). Returns the tables and those restore cannot handle: no key or a
    composite one. A key that cannot be read keeps the plan's."""
    keyed, odd = [], []
    for t in tables:
        try:
            pk = db.primary_key(t["table"])
        except Exception:  # noqa: BLE001 - the snapshot reports a real problem with this table
            pk = None
        if pk is None:
            keyed.append(t)
        elif len(pk) == 1:
            keyed.append({**t, "key": pk[0]})
        else:
            odd.append(f"{t['table']} (主キー: {', '.join(pk) or 'なし'})")
    return keyed, odd


def snapshot(db, tables: list[dict], marker: str) -> dict[str, list[dict]]:
    return {t["table"]: db.snapshot(t["table"], t["key"], render(t["where"], marker)) for t in tables}


def restore(db, guard: dict) -> tuple[bool, str]:
    """Put back the saved rows and read them again. (ok, what happened, in Japanese)."""
    tables, marker = guard["tables"], guard["marker"]
    now = snapshot(db, tables, marker)
    stmts = [s for t in tables
             for s in restore_sql(t["table"], t["key"], guard["before"][t["table"]], now[t["table"]])]
    guard["restore_sql"] = stmts
    if len(stmts) > MAX_RESTORE_ROWS:
        return False, f"変わった行が {len(stmts)} 行あり、上限 {MAX_RESTORE_ROWS} 行を超えたため自動では戻していません"
    if stmts:
        try:
            db.apply(stmts)
        except Exception as e:                       # noqa: BLE001 - reported to the owner as is
            return False, f"復旧の SQL が失敗しました: {e}"[:500]
    after = snapshot(db, tables, marker)
    left = [t for t, rows in after.items() if not same(guard["before"][t], rows)]
    if left:
        return False, f"戻した後も保存時と違うテーブルがあります: {', '.join(left)}"
    return True, f"{len(stmts)} 行を戻し、{len(tables)} テーブルが保存時と同じことを確認しました"

"""The shared dev database through psql: saved rows are read read-only, restores run in one transaction.

The connection URL is read once from its source (Key Vault) and passed to psql through PG* env vars,
never on the command line, in a log or in an error message.
"""

import json
import subprocess
from urllib.parse import parse_qs, unquote, urlparse


def exec_psql(cmd: list[str], env: dict, stdin: str) -> tuple[int, str]:
    import os
    p = subprocess.run(cmd, env={**os.environ, **env}, input=stdin, capture_output=True, text=True,
                       timeout=120)
    return p.returncode, p.stdout + p.stderr


def keyvault_url(run, vault: str, secret: str):
    return lambda: run(["az", "keyvault", "secret", "show", "--vault-name", vault, "--name", secret,
                        "--query", "value", "-o", "tsv"]).strip()


def _pg_env(url: str) -> dict:
    u = urlparse(url)
    env = {"PGHOST": u.hostname or "", "PGPORT": str(u.port or 5432),
           "PGUSER": unquote(u.username or ""), "PGPASSWORD": unquote(u.password or ""),
           "PGDATABASE": u.path.lstrip("/"),
           # Bound connection attempts even when a firewall drops the packets.
           "PGCONNECT_TIMEOUT": "10"}
    if mode := parse_qs(u.query).get("sslmode"):
        env["PGSSLMODE"] = mode[0]
    return env


class PsqlDevDb:
    def __init__(self, url_source, exec=exec_psql):
        self._source, self._exec = url_source, exec
        self._env: dict | None = None
        self._unreachable: str | None = None          # once per client (one tick): don't retry

    def _run(self, sql: str, *flags: str) -> str:
        if self._unreachable:
            raise RuntimeError(f"dev DB unreachable earlier in this tick: {self._unreachable}")
        if self._env is None:
            self._env = _pg_env(self._source())
        rc, out = self._exec(["psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", *flags],
                             self._env, sql)
        if rc != 0:
            msg = f"psql exited {rc}: {out.replace(self._env['PGPASSWORD'], '***')[-500:]}"
            if "connection to server" in out:
                self._unreachable = msg[:200]
            raise RuntimeError(msg)
        return out

    def snapshot(self, table: str, key: str, where: str) -> list[dict]:
        out = self._run("BEGIN READ ONLY;\n"
                        f"SELECT coalesce(json_agg(t ORDER BY t.\"{key}\"), '[]') "
                        f"FROM (SELECT * FROM {table} WHERE {where}) t;\nCOMMIT;\n")
        # json_agg breaks the line between elements, so read from the first [ to the last ].
        start, end = out.find("["), out.rfind("]")
        return json.loads(out[start:end + 1]) if start != -1 and end > start else []

    def primary_key(self, table: str) -> list[str]:
        out = self._run("BEGIN READ ONLY;\n"
                        "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid "
                        "AND a.attnum = ANY(i.indkey) "
                        f"WHERE i.indrelid = '{table}'::regclass AND i.indisprimary "
                        "ORDER BY array_position(i.indkey, a.attnum);\nCOMMIT;\n")
        return [line.strip() for line in out.splitlines() if line.strip()]

    def apply(self, statements: list[str]) -> None:
        self._run("".join(f"{s};\n" for s in statements), "-1")

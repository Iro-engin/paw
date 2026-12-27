"""DevEnv backed by the owner's signed-in agent-browser session, /health and the repo's smoke script.

The bearer token is read from a request the dev frontend itself made; it is kept in memory for
one tick and never logged or written anywhere.
"""

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from paw.adapters.runner import CommandFailed
from paw.orchestrator.ports import BrowserHung  # noqa: F401  (raised here, caught by the tick)

log = logging.getLogger("paw.dev_env")
_STEP_ERRORS = (CommandFailed, subprocess.TimeoutExpired)


# A form field named by its aria-label, its <label> text or its placeholder is on the page.
_FIELD_SHOWN = ("(() => { const t = %s; const f = [...document.querySelectorAll("
                "'input, textarea, select, [role=combobox]')]; return f.some(e => "
                "e.getAttribute('aria-label') === t || e.placeholder === t || "
                "[...(e.labels || [])].some(l => l.innerText.trim().startsWith(t))); })()")

_BLANK_PAGE = "(document.body.innerText || '').trim() === ''"
_ROUTE_TO = "history.pushState({{}}, '', {path}); window.dispatchEvent(new PopStateEvent('popstate')); 1"
_CLICK_TEXT = (
    "(() => { const t = %s;"
    " const els = [...document.querySelectorAll('button, a, [role=tab], [role=button], "
    "[role=menuitem], [role=link], [role=treeitem], [role=option]')]"
    ".filter(e => (e.innerText || e.getAttribute('aria-label') || '').trim().includes(t));"
    " els.sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);"
    " if (!els.length) return false; els[0].click(); return true; })()")
_SSO_CLICK = ("(() => { const b = [...document.querySelectorAll('button')]"
              ".find(x => x.textContent.trim() === %s); if (b) b.click(); return !!b; })()")
_REQ = re.compile(r"^\[(?P<id>[^\]]+)\] (?P<method>\w+) (?P<url>\S+) \(.*\) (?P<status>\d+)$")


def _same_origin(url: str, base: str) -> bool:
    try:
        candidate, expected = urlsplit(url), urlsplit(base)
    except ValueError:
        return False
    return (candidate.scheme, candidate.netloc) == (expected.scheme, expected.netloc)


def _local_route(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//") or "\\" in value:
        raise ValueError(f"{field} must be a path on the configured origin")
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_get(url: str, headers: dict) -> tuple[int, str]:
    req = urllib.request.Request(url, headers=headers)
    open_request = urllib.request.urlopen
    if req.has_header("Authorization"):
        open_request = urllib.request.build_opener(_NoRedirect()).open
    try:
        with open_request(req, timeout=30) as r:
            return r.status, r.read(200_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(2000).decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError) as e:
        return 0, f"unreachable: {e.__class__.__name__}"


def exec_env(cmd: list[str], env: dict) -> tuple[int, str]:
    p = subprocess.run(cmd, env={**os.environ, **env}, capture_output=True, text=True, timeout=600)
    return p.returncode, p.stdout + p.stderr


class DisplayHold:
    """Use a bounded display wake on macOS so the browser can capture screenshots."""

    def __init__(self, spawn=subprocess.Popen, seconds: int = 300, clock=time.monotonic):
        self._spawn, self._seconds, self._clock = spawn, seconds, clock
        self._proc, self._since = None, 0.0

    def __call__(self) -> None:
        if (self._proc is None or self._proc.poll() is not None
                or self._clock() - self._since > self._seconds - 120):
            self._proc = self._spawn(["caffeinate", "-d", "-u", "-t", str(self._seconds)])
            self._since = self._clock()


_DISPLAY_HOLD = DisplayHold()


class AgentBrowserDev:
    def __init__(self, run, api_base, web_base, session, clone_dir, base, smoke_script,
                 evidence_dir, http_get=http_get, exec_env=exec_env,
                 free_memory_pct=None, memory_floor_pct=None, state_dir=None, *,
                 token_check_path: str, probe_path="/", login_path="/login", login_text=None,
                 sign_in_button_text=None, health_path="/health", revision_field="revision"):
        self._run = run
        self._free_memory, self._memory_floor = free_memory_pct, memory_floor_pct
        self._state_dir = Path(state_dir) if state_dir else None
        self._api, self._web = api_base.rstrip("/"), web_base.rstrip("/")
        self._session, self._clone, self._base = session, clone_dir, base
        self._smoke, self._evidence = smoke_script, Path(evidence_dir)
        self._http, self._exec = http_get, exec_env
        self._token_check = _local_route(token_check_path, "token_check_path")
        self._probe_path = _local_route(probe_path, "probe_path")
        self._login_path = _local_route(login_path, "login_path").rstrip("/") or "/"
        self._login_text = login_text
        self._sign_in_button_text = sign_in_button_text
        self._health_path = _local_route(health_path, "health_path")
        self._revision_field = revision_field
        self._token: str | None = None
        self._token_read = False
        self._browser_timed_out = False               # once this tick: skip further screenshots
        self._hung = False                            # once this tick: send no more browser commands
        self._keep_awake = _DISPLAY_HOLD if sys.platform == "darwin" else lambda: None
        self.db = None                                # set when the repo configures dev_verify.db

    def _ab(self, *args: str) -> str:
        # Keep a visible browser session and load its saved state after a restart.
        if self._hung:
            raise BrowserHung("agent-browser stopped answering earlier in this tick")
        try:
            return self._run(["agent-browser", "--headed", "--session", self._session,
                              "--session-name", self._session, *args])
        except subprocess.TimeoutExpired as e:
            if args and args[0] == "screenshot":
                raise                                # display off: screenshots are skipped, not fatal
            self._hung = True
            self._restart_if_stuck()
            raise BrowserHung(f"agent-browser {args[0] if args else ''} timed out") from e

    # Restart a browser only after repeated hangs and leave an active sign-in alone.
    HANG_AGAIN_S = 1800

    def _hang_mark(self) -> Path:
        return self._evidence / f".hung-{self._session}"

    def _owner_window_open(self) -> bool:
        try:
            return time.time() - float(self._window_mark().read_text()) <= self.SIGN_IN_WINDOW_S
        except (OSError, ValueError):
            return False

    def _restart_if_stuck(self) -> None:
        mark = self._hang_mark()
        try:
            since = float(mark.read_text())
        except (OSError, ValueError):
            since = None
        if since is None or time.time() - since > self.HANG_AGAIN_S:
            self._evidence.mkdir(parents=True, exist_ok=True)
            mark.write_text(str(time.time()))
            log.warning("agent-browser hung (session %s); restarting it if it hangs again", self._session)
            return
        if self._owner_window_open():
            log.warning("agent-browser hung again but the owner's sign-in window is open; not restarting")
            return
        if self._short_on_memory():
            log.warning("agent-browser hung again while the Mac is short on memory; not restarting "
                        "(session %s)", self._session)
            return
        mark.unlink(missing_ok=True)
        try:
            self._run(["agent-browser", "--session", self._session, "close"])
            log.warning("agent-browser hung twice in a row; closed session %s to restart it", self._session)
        except Exception as e:
            log.error("agent-browser restart failed (session %s)", self._session, extra={"error": repr(e)})
            return
        self._load_state()

    # Delay a browser restart while the host is short on memory.
    def _short_on_memory(self) -> bool:
        if self._free_memory is None or self._memory_floor is None:
            return False
        try:
            return self._free_memory() < self._memory_floor
        except Exception as e:
            log.warning("free memory could not be read; restarting anyway", extra={"error": repr(e)})
            return False

    # Closing drops the identity provider's session-only cookies and the app's sessionStorage, which
    # --session-name does not bring back. A signed-in keepalive saves them (owner-only file) and
    # a restart loads them into the same session; they are never copied to another session.
    def _state_file(self) -> Path | None:
        return self._state_dir / f"{self._session}.json" if self._state_dir else None

    def _save_state(self) -> None:
        path = self._state_file()
        if path is None:
            return
        try:
            self._state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self._state_dir, 0o700)
            self._ab("state", "save", str(path))
            os.chmod(path, 0o600)
        except BrowserHung:
            raise
        except Exception as e:
            log.warning("browser state could not be saved (session %s)", self._session,
                        extra={"error": repr(e)})

    def _load_state(self) -> None:
        path = self._state_file()
        if path is None or not path.exists():
            return
        try:
            self._run(["agent-browser", "--headed", "--session", self._session,
                       "--session-name", self._session, "state", "load", str(path)])
            log.warning("restored the saved sign-in into session %s", self._session)
        except Exception as e:
            log.error("saved sign-in could not be restored (session %s)", self._session,
                      extra={"error": repr(e)})

    def _signed_in(self) -> bool:
        url = self._ab("get", "url").strip()
        if not _same_origin(url, self._web):
            return False
        path = urlsplit(url).path.rstrip("/") or "/"
        if path == self._login_path or path.startswith(self._login_path + "/"):
            return False
        # The app can sit on its own URL with the sign-in panel up, or blank, after a failed
        # session refresh.
        try:
            marker = _BLANK_PAGE
            if self._login_text:
                marker = f"(document.body.innerText || '').includes({json.dumps(self._login_text)}) || {marker}"
            return json.loads(self._ab("eval", marker) or "false") is not True
        except (json.JSONDecodeError, TypeError):
            return True

    def _open(self, url: str, full: bool = False) -> bool:
        """Navigate within the signed-in app, with a full load when needed."""
        if not full and "?" not in url and self._signed_in():
            self._ab("pushstate", url)
            self._ab("wait", "1500")
            if self._signed_in():
                return True
        self._ab("open", url)
        self._ab("wait", "--load", "networkidle")
        # The app drops to /login a moment after its token refresh fails; wait for that.
        self._ab("wait", "3000")
        if self._signed_in():
            return True
        if not self._sign_in_button_text or not _same_origin(self._ab("get", "url").strip(), self._web):
            return False
        self._ab("eval", _SSO_CLICK % json.dumps(self._sign_in_button_text))
        self._ab("wait", "--load", "networkidle")
        self._ab("wait", "3000")
        if not self._signed_in():
            return False
        if self._ab("get", "url").strip() != url:
            self._ab("pushstate", url)
            self._ab("wait", "1500")
        return self._signed_in()

    SIGN_IN_WINDOW_S = 1800

    def _window_mark(self) -> Path:
        return self._evidence / f".sign-in-window-{self._session}"

    def _refresh_route(self) -> None:
        for route, wait_ms in ((self._probe_path, "1500"), ("/", "3000")):
            url = self._web + route
            self._ab("eval", _ROUTE_TO.format(path=json.dumps(url)))
            self._ab("wait", wait_ms)

    def keepalive(self) -> bool:
        """Refresh the app in place and save its session state while signed in."""
        if self._signed_in():
            self._refresh_route()
            if self._signed_in():
                self._save_state()
                return True
        if self._open(self._web + "/", full=True):
            self._save_state()
            return True
        return False

    def open_for_sign_in(self) -> bool:
        """Reuse a valid sign-in in place, or open a visible window for the owner."""
        if self.sign_in_in_progress():
            return False                             # the window is already up for the owner
        if self.keepalive():
            self._token_read = False                 # read the fresh bearer on the next token()
            return True
        try:
            self._ab("close")
        except Exception:
            pass
        self._ab("open", self._web + "/")   # already headed via _ab
        self._evidence.mkdir(parents=True, exist_ok=True)
        self._window_mark().write_text(str(time.time()))
        return False

    def sign_in_in_progress(self) -> bool:
        """Keep the owner's sign-in window open while authentication is in progress."""
        try:
            mark = float(self._window_mark().read_text())
        except (OSError, ValueError):
            return False
        if time.time() - mark > self.SIGN_IN_WINDOW_S:
            return False
        try:
            if self._signed_in():
                self._window_mark().unlink(missing_ok=True)
                return False
        except Exception:
            pass
        return True

    def token(self) -> str | None:
        if not self._token_read:
            self._token_read = True
            self._token = self._read_token()
        return self._token

    def _captured_token(self) -> str | None:
        listing = self._ab("network", "requests", "--filter", self._api,
                           "--type", "xhr,fetch")
        for line in reversed(listing.splitlines()):                 # newest first
            m = _REQ.match(line.strip())
            if not (m and m["method"] == "GET" and m["status"].startswith("2")
                    and _same_origin(m["url"], self._api)):
                continue
            detail = json.loads(self._ab("network", "request", m["id"], "--json"))
            headers = {k.lower(): v for k, v in detail.get("data", {}).get("headers", {}).items()}
            auth = headers.get("authorization") or ""
            if auth.startswith("Bearer "):
                return auth[len("Bearer "):]
        return None

    def _valid(self, token: str) -> bool:
        status, _ = self._http(self._api + self._token_check, {"Authorization": f"Bearer {token}"})
        return 200 <= status < 300

    def _read_token(self) -> str | None:
        """Use the browser's current bearer, refreshing the app in place when necessary."""
        if self._signed_in():
            tok = self._captured_token()
            if tok and self._valid(tok):
                return tok
            # Let the signed-in app make a fresh request before attempting a reload.
            self._ab("network", "requests", "--clear")
            self._refresh_route()
            tok = self._captured_token()
            if tok and self._valid(tok):
                return tok
        self._ab("network", "requests", "--clear")
        # The top page shows the "Sign in" button when the session is gone; deep
        # routes render blank instead. After signing in, the app loads data with a fresh bearer.
        if not self._open(self._web + "/", full=True):
            return None
        tok = self._captured_token()
        return tok if tok and self._valid(tok) else None

    def is_live(self, merge_sha: str) -> bool:
        status, body = self._http(self._api + self._health_path, {})
        if status != 200:
            return False
        try:
            rev = json.loads(body).get(self._revision_field)
        except (json.JSONDecodeError, AttributeError):
            return False
        if not isinstance(rev, str) or not rev or rev.startswith("-"):
            return False
        if rev == merge_sha:
            return True
        self._run(["git", "-C", self._clone, "fetch", "-q", "origin", self._base])
        try:
            self._run(["git", "-C", self._clone, "merge-base", "--is-ancestor", merge_sha, rev])
            return True
        except CommandFailed:
            return False

    def smoke(self, token: str) -> tuple[bool, str]:
        if not self._smoke:
            return True, "no smoke script configured"
        self._run(["git", "-C", self._clone, "fetch", "-q", "origin", self._base])
        script = self._run(["git", "-C", self._clone, "show", f"origin/{self._base}:{self._smoke}"])
        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
            f.write(script)
        try:
            rc, log = self._exec(["bash", f.name], {"BASE_URL": self._api, "AUTH_TOKEN": token})
        finally:
            os.unlink(f.name)
        return rc == 0, log

    def get(self, path: str, token: str) -> tuple[int, str]:
        if not (path.startswith("/") and not path.startswith("//")):
            raise ValueError(f"dev checks use relative paths only: {path!r}")
        return self._http(self._api + path, {"Authorization": f"Bearer {token}"})

    def _screen(self) -> str:
        out = self._ab("eval", "document.body.innerText")
        try:
            text = json.loads(out)
        except json.JSONDecodeError:
            text = out
        return text if isinstance(text, str) else str(text)

    def _click_text(self, text: str) -> None:
        """Click the smallest matching interactive element, then try the browser's text locator."""
        try:
            pressed = json.loads(self._ab("eval", _CLICK_TEXT % json.dumps(text)) or "false")
        except json.JSONDecodeError:
            pressed = False
        if pressed is not True:
            self._ab("find", "text", text, "click")

    def flow(self, steps: list[dict], shot: str) -> dict:
        """Use the app like a user: open, click, type, pick options and check the screen. Whether a
        case may write is decided by its plan (saved data only), not here."""
        for st in steps:
            if "open" in st and not (st["open"].startswith("/") and not st["open"].startswith("//")):
                raise ValueError(f"dev flows use relative paths only: {st['open']!r}")
        self._evidence.mkdir(parents=True, exist_ok=True)
        screen = ""
        for i, st in enumerate(steps):
            (kind, value), = st.items()
            if kind == "open":
                if not self._open(self._web + value):
                    return self._flow_result("fail", i, shot, "sign-in screen")
            elif kind in ("click", "fill", "select"):
                try:
                    self._act(kind, value)
                except _STEP_ERRORS as e:
                    # A missing element fails only its case.
                    log.warning("dev flow step %s %r failed: %s", kind, value, str(e)[:200])
                    return self._flow_result("fail", i, shot,
                                             f"{kind} の対象が見つかりません: {value} / 画面: "
                                             f"{self._screen_or_blank()}")
            else:
                if not self._signed_in():
                    return self._flow_result("fail", i, shot, "dropped to the sign-in screen")
                screen = self._screen()
                ok = (value in screen) if kind == "expect" else (value not in screen)
                if not ok:
                    return self._flow_result("fail", i, shot, screen)
        return self._flow_result("pass", None, shot, screen)

    def _wait_field(self, name: str) -> None:
        """Wait for a field rendered after navigation before trying its locator."""
        try:
            self._ab("wait", "--fn", _FIELD_SHOWN % json.dumps(name, ensure_ascii=False))
        except _STEP_ERRORS:
            pass

    def _act(self, kind: str, value) -> None:
        if kind == "click":
            self._click_text(value)
            self._ab("wait", "1500")
        elif kind == "fill":
            text = value["value"] if "value" in value else value["repeat"] * value["times"]
            self._wait_field(value["label"])
            try:
                self._ab("find", "label", value["label"], "fill", text)
            except _STEP_ERRORS:
                # Try the placeholder when the field's visible label did not resolve.
                self._ab("find", "placeholder", value["label"], "fill", text)
        else:
            # Fluent UI dropdowns are buttons with a listbox, not <select>: open, then pick.
            self._wait_field(value["label"])
            self._ab("find", "label", value["label"], "click")
            self._ab("wait", "500")
            self._click_text(value["option"])
            self._ab("wait", "500")

    def _screen_or_blank(self) -> str:
        try:
            return self._screen()
        except _STEP_ERRORS:
            log.warning("dev screen not readable after a failed step", exc_info=True)
            return ""

    def _screenshot(self, shot: str) -> None:
        try:
            self._keep_awake()
        except Exception:  # noqa: BLE001 - not a Mac or no caffeinate: capture anyway
            log.warning("could not hold the display awake before a screenshot", exc_info=True)
        self._ab("screenshot", str(self._evidence / shot))

    def _flow_result(self, result, failed_step, shot, evidence) -> dict:
        if self._browser_timed_out:
            shot = None                              # Leave the next screenshot to a fresh browser session.
        else:
            try:
                self._screenshot(shot)
            except subprocess.TimeoutExpired:
                self._browser_timed_out = True
                log.warning("agent-browser screenshot timed out; disabling screenshots for this tick",
                            exc_info=True)
                shot = None
            except BrowserHung:
                raise
            except Exception:
                shot = None
        return {"result": result, "failed_step": failed_step, "screenshot": shot,
                "evidence": (evidence or "")[:500]}

    def page(self, path: str, shot: str) -> str:
        if not (path.startswith("/") and not path.startswith("//")):
            raise ValueError(f"dev checks use relative paths only: {path!r}")
        if not self._open(self._web + path):
            return ""
        self._evidence.mkdir(parents=True, exist_ok=True)
        if not self._browser_timed_out:
            try:
                self._screenshot(shot)
            except subprocess.TimeoutExpired:
                self._browser_timed_out = True
                log.warning("agent-browser screenshot timed out; disabling screenshots for this tick",
                            exc_info=True)
            except _STEP_ERRORS:
                log.warning("dev screenshot %s failed; reading the screen anyway", shot, exc_info=True)
        out = self._ab("eval", "document.body.innerText")
        try:
            text = json.loads(out)
        except json.JSONDecodeError:
            text = out
        return text if isinstance(text, str) else str(text)

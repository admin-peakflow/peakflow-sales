"""Web UI: run grizly from a browser instead of a terminal. Standard library only.

    python3 grizly.py ui --port 8000          # GRIZLY_UI_PASSWORD must be set

One job at a time, each one a plain `python3 grizly.py …` subprocess in the data
directory, so the UI does exactly what the CLI does. Its output goes to
`logs/<time>-<command>.log` next to the CSVs, which the page shows live and
lets you download. Files can be downloaded and CSVs uploaded (an input list, or
the suppression lists neoslovovat.csv / klienti.csv). Nothing can be deleted
from the UI.

Security: HTTP Basic auth on every request except /healthz (password from
GRIZLY_UI_PASSWORD, the UI refuses to start without one), POSTs need the
`X-Grizly` header so another site cannot submit a form, arguments are built from
whitelisted fields (no shell), and every path stays inside the data directory.

Runs started elsewhere (e.g. by the Hermes agent on its own box) can report here:
POST /api/external with `Authorization: Bearer $GRIZLY_FEED_TOKEN` and a JSON
snapshot {source, runs: [{id, status, step, done, total, ok, failed, ..., logs:
[{name, text}]}]}. The page shows them read-only under "Běhy mimo UI" (no stop
button: the UI does not own those processes). Without GRIZLY_FEED_TOKEN the
endpoint is off.

Read-only data export for a warehouse sync (BigQuery on the Hermes box): GET
/api/export/files lists every .csv/.jsonl (archived runs too; no cache, logs, ledger) and GET
/api/export/file?path=... returns one, both with `Authorization: Bearer
$GRIZLY_EXPORT_TOKEN`. A separate token from the feed one: this one can read lead data.
Without GRIZLY_EXPORT_TOKEN the endpoints are off.
"""

from __future__ import annotations

import base64
import hmac
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from grizly import llm, sources
from grizly import profile as profiles

ENTRY = Path(__file__).resolve().parent.parent / "grizly.py"
LOG_DIR = "logs"
EXTERNAL_DIR = "external"   # snapshots + log tails of runs started outside the UI
HIDDEN = {"grizly-cache", LOG_DIR, "_archiv", "ledger", EXTERNAL_DIR}   # not listed as data files
EXT_ID = re.compile(r"^[\w.-]{1,80}$")
EXT_MAX_BODY = 4 * 1024 * 1024
EXT_MAX_LOG = 200_000          # chars kept per log tail
EXT_STATUSES = {"running", "done", "stopped", "failed", "waiting", "idle"}
MAX_UPLOAD = 50 * 1024 * 1024
# a file name, optionally one folder deep: run-1300/chunk-06.csv
REL_PATH = re.compile(r"^(?:[\w.-]+/)?[\w.-]+$")
CSV_NAME = re.compile(r"^[\w.-]+\.csv$")
MODELS = ("sonnet", "opus", "haiku")


class BadRequest(ValueError):
    pass


# --------------------------------------------------------------------------- jobs

@dataclass
class Job:
    id: str
    action: str
    argv: list[str]
    log: str
    started: float
    finished: float | None = None
    returncode: int | None = None
    pid: int | None = None

    @property
    def running(self) -> bool:
        return self.finished is None


class Runner:
    """Starts grizly subprocesses, one at a time, and remembers the last ones."""

    def __init__(self, data: Path) -> None:
        self.data = data
        self.lock = threading.Lock()
        self.current: Job | None = None
        self.proc: subprocess.Popen[bytes] | None = None
        self.history: list[Job] = []

    def start(self, action: str, argv: list[str]) -> Job:
        with self.lock:
            if self.current and self.current.running:
                raise BadRequest(f"už běží úloha {self.current.action} — počkej, nebo ji zastav")
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            log_rel = f"{LOG_DIR}/{stamp}-{action}.log"
            (self.data / LOG_DIR).mkdir(exist_ok=True)
            log_path = self.data / log_rel
            cmd = [sys.executable, "-u", str(ENTRY), *argv]
            with log_path.open("wb") as fh:
                fh.write(f"$ grizly {' '.join(argv)}\n\n".encode())
                fh.flush()
                proc = subprocess.Popen(  # list argv, no shell
                    cmd, cwd=self.data, stdout=fh, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, start_new_session=True)
            job = Job(id=stamp, action=action, argv=argv, log=log_rel, started=time.time(),
                      pid=proc.pid)
            self.current, self.proc = job, proc
            self.history.insert(0, job)
            del self.history[20:]
            threading.Thread(target=self._wait, args=(job, proc), daemon=True).start()
            return job

    def _wait(self, job: Job, proc: subprocess.Popen[bytes]) -> None:
        rc = proc.wait()
        with self.lock:
            job.returncode, job.finished = rc, time.time()
            with (self.data / job.log).open("a", encoding="utf-8") as fh:
                fh.write(f"\n[konec, návratový kód {rc}]\n")

    def stop(self) -> bool:
        """SIGINT, like Ctrl+C: grizly writes what it has and ends."""
        with self.lock:
            if not (self.current and self.current.running and self.proc):
                return False
            try:
                os.killpg(self.proc.pid, signal.SIGINT)
            except ProcessLookupError:
                return False
            return True


# --------------------------------------------------------------------------- commands

def _int(v: Any, lo: int, hi: int, name: str) -> int:
    try:
        n = int(str(v or 0).strip() or 0)
    except ValueError:
        raise BadRequest(f"{name}: není číslo") from None
    if not lo <= n <= hi:
        raise BadRequest(f"{name}: povoleno {lo}–{hi}")
    return n


def _text(v: Any, name: str, pattern: str = r"^[\w ,.\-/&'\"()+]*$", max_len: int = 200) -> str:
    s = str(v or "").strip()
    if len(s) > max_len or not re.match(pattern, s):
        raise BadRequest(f"{name}: nepovolené znaky")
    return s


def _csv_out(v: Any, default: str) -> str:
    name = str(v or "").strip() or default
    if not name.endswith(".csv"):
        name += ".csv"
    if not CSV_NAME.match(name):
        raise BadRequest("výstupní soubor: jen písmena, čísla, - _ . a přípona .csv")
    return name


def _csv_in(data: Path, v: Any) -> str:
    rel = str(v or "").strip()
    if not rel.endswith(".csv") or not REL_PATH.match(rel) or not (data / rel).is_file():
        raise BadRequest(f"vstupní soubor {rel or '(žádný)'} neexistuje")
    return rel


def build_argv(data: Path, action: str, p: dict[str, Any]) -> list[str]:
    """Form fields -> grizly arguments. Only known fields, every value checked."""
    if action == "selftest":
        return ["selftest"]
    if action == "pull":
        argv = ["pull", "--out", _csv_out(p.get("out"), "grizly.csv")]
        market = _text(p.get("market"), "trh", r"^[a-z0-9_-]{0,20}$", 20)
        if market:
            argv += ["--market", market]
        regions = [_text(r, "kraj", r"^[\w-]+$", 20) for r in p.get("regions") or []]
        if regions:
            argv += ["--region", ",".join(regions)]
        # digits for NACE-style codes; letters and * for name keywords (de-gleif)
        industry = _text(p.get("industry"), "obory", r"^(?!-)[\w.,* -]*$", 2000)
        if industry:
            argv += ["--industry", industry.replace(" ", "")]
        limit = _int(p.get("limit"), 0, 100_000, "počet firem")
        if limit:
            argv += ["--limit", str(limit)]
        if p.get("no_detail"):
            argv.append("--no-detail")
        return argv
    if action == "enrich":
        src = _csv_in(data, p.get("input"))
        argv = ["enrich", "--in", src]
        if str(p.get("output") or "").strip():
            argv += ["--out", _csv_out(p.get("output"), "")]
        limit = _int(p.get("limit"), 0, 100_000, "počet firem")
        if limit:
            argv += ["--limit", str(limit)]
        model = str(p.get("model") or "sonnet")
        if model not in MODELS:
            raise BadRequest("neznámý model")
        argv += ["--model", model,
                 "--workers", str(_int(p.get("workers") or 3, 1, 8, "souběžně"))]
        if p.get("dry_run"):
            argv.append("--dry-run")
        return argv
    if action == "classify":
        return ["classify", "--in", _csv_in(data, p.get("input"))]
    if action == "import":
        argv = ["import", "--in", _csv_in(data, p.get("input")),
                "--out", _csv_out(p.get("output"), "grizly.csv")]
        country = _text(p.get("country"), "země", r"^[A-Za-z]{0,2}$", 2).upper()
        if country:
            argv += ["--country", country]
        if p.get("details"):
            argv.append("--details")
        for line in str(p.get("maps") or "").splitlines():
            if line.strip():
                argv += ["--map", _text(line, "mapování", r"^[\w]+=[^=\n]+$", 120)]
        return argv
    if action == "probe":
        argv = ["probe", "--id", _text(p.get("id"), "IČO", r"^[\w-]{1,20}$", 20),
                "--name", _text(p.get("name"), "název", max_len=200)]
        if not argv[-1]:
            raise BadRequest("název firmy je povinný")
        city = _text(p.get("city"), "město")
        web = _text(p.get("web"), "web", r"^[\w.:/\-]*$")
        if city:
            argv += ["--city", city]
        if web:
            argv += ["--web", web]
        if p.get("dry_run"):
            argv.append("--dry-run")
        return argv
    raise BadRequest(f"neznámá akce {action}")


# --------------------------------------------------------------------------- data

def list_files(data: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for path in sorted(data.rglob("*")):
        rel = path.relative_to(data)
        if (not path.is_file() or rel.parts[0] in HIDDEN or len(rel.parts) > 2
                or rel.name.startswith(".")):
            continue
        st = path.stat()
        out.append({"path": rel.as_posix(), "size": st.st_size, "mtime": st.st_mtime})
    out.sort(key=lambda f: f["mtime"], reverse=True)
    return out


EXPORT_SKIP = {"grizly-cache", LOG_DIR, "ledger", EXTERNAL_DIR}


def export_files(data: Path) -> list[dict[str, Any]]:
    """Everything a warehouse sync needs: every .csv/.jsonl at any depth, archived runs included
    (_archiv), without cache, logs, ledger and the external-run snapshots."""
    out: list[dict[str, Any]] = []
    for path in sorted(data.rglob("*")):
        rel = path.relative_to(data)
        if (not path.is_file() or rel.parts[0] in EXPORT_SKIP
                or path.suffix not in (".csv", ".jsonl")
                or any(p.startswith(".") for p in rel.parts)):
            continue
        st = path.stat()
        out.append({"path": rel.as_posix(), "size": st.st_size, "mtime": st.st_mtime})
    return out


def list_logs(data: Path, limit: int = 30) -> list[dict[str, Any]]:
    d = data / LOG_DIR
    if not d.is_dir():
        return []
    logs = sorted(d.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    return [{"path": f"{LOG_DIR}/{p.name}", "size": p.stat().st_size,
             "mtime": p.stat().st_mtime} for p in logs]


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) < 1e12 else None


def save_external(data: Path, body: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """Validate + store a snapshot of runs started outside the UI. Text fields are cut, ids
    whitelisted, log tails stored as files under external/ (never served as data files)."""
    now = time.time() if now is None else now
    if not isinstance(body, dict) or not isinstance(body.get("runs"), list):
        raise BadRequest("očekávám {runs: [...]}")
    d = data / EXTERNAL_DIR
    (d / "logs").mkdir(parents=True, exist_ok=True)
    runs = []
    for r in body["runs"][:50]:
        if not isinstance(r, dict) or not EXT_ID.match(str(r.get("id") or "")):
            raise BadRequest("běh bez platného id")
        status = str(r.get("status") or "idle")
        run: dict[str, Any] = {
            "id": str(r["id"]), "status": status if status in EXT_STATUSES else "idle",
            "title": str(r.get("title") or r["id"])[:120],
            "step": str(r.get("step") or "")[:80],
            "current": str(r.get("current") or "")[:120],
            "message": str(r.get("message") or "")[:300],
            **{k: _num(r.get(k)) for k in ("done", "total", "ok", "failed", "eta_s", "rate_per_min",
                                           "started", "updated", "regions_done", "regions_total")},
            "logs": [],
        }
        for lg in (r.get("logs") or [])[:20]:
            name = str((lg or {}).get("name") or "")
            if not EXT_ID.match(name):
                continue
            rel = f"{run['id']}--{name}"
            text = str(lg.get("text") or "")[-EXT_MAX_LOG:]
            (d / "logs" / f"{rel}.log").write_text(text, encoding="utf-8")
            status_txt = str(lg.get("status") or "")[:20]
            run["logs"].append({"name": name, "path": rel, "status": status_txt,
                                "done": _num(lg.get("done")), "total": _num(lg.get("total"))})
        runs.append(run)
    snap = {"source": str(body.get("source") or "externí")[:60], "received": now, "runs": runs}
    tmp = d / "state.json.tmp"
    tmp.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    tmp.replace(d / "state.json")
    return snap


def load_external(data: Path, now: float | None = None) -> dict[str, Any] | None:
    now = time.time() if now is None else now
    try:
        raw = (data / EXTERNAL_DIR / "state.json").read_text(encoding="utf-8")
        snap: dict[str, Any] = json.loads(raw)
    except (OSError, ValueError):
        return None
    snap["stale"] = now - float(snap.get("received") or 0) > 300  # reporter silent 5 min
    return snap


def external_log(data: Path, rel: str) -> str:
    if not re.match(r"^[\w.-]{1,80}--[\w.-]{1,80}$", rel):
        raise BadRequest("neplatný log")
    path = data / EXTERNAL_DIR / "logs" / f"{rel}.log"
    if not path.is_file():
        raise BadRequest("log neexistuje")
    return path.read_text(encoding="utf-8", errors="replace")


def safe_path(data: Path, rel: str) -> Path:
    if not REL_PATH.match(rel) or rel.split("/")[0] == "grizly-cache":
        raise BadRequest("neplatná cesta")
    path = (data / rel).resolve()
    if data.resolve() not in path.parents or not path.is_file():
        raise BadRequest("soubor neexistuje")
    return path


def meta(profile_name: str | None) -> dict[str, Any]:
    p = profiles.load(profile_name)
    market = p.market(None) if p.markets else None
    markets: dict[str, dict[str, Any]] = {}
    for key, m in p.markets.items():
        try:
            src = sources.get(m.source, "grizly-ui")
            info = {"country": src.country, "source": m.source, "scheme": src.industry_scheme,
                    "regions": src.regions()}
        except Exception:
            info = {"country": "", "source": m.source, "scheme": "", "regions": {}}
        markets[key] = {**info, "default_codes": ",".join(m.industry_codes)}
    regions: dict[str, str] = markets[market.key]["regions"] if market else {}
    try:
        token = llm.oauth_token()
        auth = {"ok": True, "text": f"OAuth token {token[:10]}…{token[-4:]}"}
    except RuntimeError as e:
        auth = {"ok": False, "text": str(e)}
    return {"profile": p.name, "regions": regions, "models": MODELS, "auth": auth,
            "default_codes": ",".join(market.industry_codes) if market else "",
            "markets": markets, "default_market": market.key if market else ""}


# --------------------------------------------------------------------------- http

def _bearer_ok(got: str, token: str) -> bool:
    """Constant-time bearer check; a token shorter than 24 chars counts as unset (endpoint off)."""
    if len(token) < 24:
        return False
    return hmac.compare_digest(got.encode(), f"Bearer {token}".encode())


def make_handler(runner: Runner, user: str, password: str, profile_name: str | None,
                 page: bytes, feed_token: str = "",
                 export_token: str = "") -> type[BaseHTTPRequestHandler]:
    expected = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "grizly-ui"

        def log_message(self, format: str, *args: Any) -> None:
            if not self.path.startswith(("/api/state", "/api/log", "/healthz")):
                sys.stderr.write(f"{self.address_string()} {format % args}\n")

        # ---------------------------------------------------------------- helpers
        def _authorized(self) -> bool:
            got = self.headers.get("Authorization", "")
            if hmac.compare_digest(got.encode(), expected.encode()):
                return True
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("WWW-Authenticate", 'Basic realm="grizly", charset="UTF-8"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def _send(self, status: int, body: bytes, ctype: str,
                  extra: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj: Any, status: int = 200) -> None:
            self._send(status, json.dumps(obj, ensure_ascii=False).encode(),
                       "application/json; charset=utf-8")

        def _error(self, msg: str, status: int = 400) -> None:
            self._json({"error": msg}, status)

        def _body(self, limit: int) -> bytes:
            n = int(self.headers.get("Content-Length") or 0)
            if n > limit:
                raise BadRequest(f"soubor je větší než {limit // 1024 // 1024} MB")
            return self.rfile.read(n)

        def _state(self) -> dict[str, Any]:
            with runner.lock:
                job = asdict(runner.current) if runner.current else None
                if job is not None and runner.current is not None:
                    job["running"] = runner.current.running
            return {"job": job, "files": list_files(runner.data),
                    "logs": list_logs(runner.data), "now": time.time(),
                    "external": load_external(runner.data)}

        # ---------------------------------------------------------------- GET
        def do_GET(self) -> None:
            url = urlparse(self.path)
            if url.path == "/healthz":
                self._send(200, b"ok", "text/plain")
                return
            q = parse_qs(url.query)
            if url.path.startswith("/api/export/"):
                # machine endpoint for the warehouse sync: own bearer token, read-only
                if not _bearer_ok(self.headers.get("Authorization", ""), export_token):
                    self._error("neautorizováno", 401)
                    return
                try:
                    if url.path == "/api/export/files":
                        self._json({"files": export_files(runner.data), "now": time.time()})
                    elif url.path == "/api/export/file":
                        rel = q.get("path", [""])[0]
                        if rel not in {f["path"] for f in export_files(runner.data)}:
                            raise BadRequest("soubor není v seznamu")
                        # rel is one of our own listed paths; refuse anything resolving outside
                        path = (runner.data / rel).resolve()
                        if runner.data.resolve() not in path.parents:
                            raise BadRequest("neplatná cesta")
                        self._send(200, path.read_bytes(), "application/octet-stream")
                    else:
                        self._error("nenalezeno", 404)
                except (BadRequest, ValueError, OSError) as e:
                    self._error(str(e))
                return
            if not self._authorized():
                return
            try:
                if url.path == "/":
                    self._send(200, page, "text/html; charset=utf-8")
                elif url.path == "/api/meta":
                    self._json(meta(profile_name))
                elif url.path == "/api/state":
                    self._json(self._state())
                elif url.path == "/api/external/log":
                    self._json({"text": external_log(runner.data, q.get("path", [""])[0])})
                elif url.path == "/api/log":
                    path = safe_path(runner.data, q.get("path", [""])[0])
                    offset = max(0, int(q.get("offset", ["0"])[0] or 0))
                    with path.open("rb") as fh:
                        size = path.stat().st_size
                        if offset > size:
                            offset = 0
                        # first view: only the tail of a long log
                        if offset == 0 and size > 200_000:
                            offset = size - 200_000
                        fh.seek(offset)
                        chunk = fh.read(1_000_000)
                    self._json({"text": chunk.decode("utf-8", "replace"),
                                "offset": offset + len(chunk)})
                elif url.path.startswith("/files/"):
                    rel = url.path[len("/files/"):]
                    path = safe_path(runner.data, rel)
                    ctype = ("text/csv; charset=utf-8" if path.suffix == ".csv"
                             else "text/plain; charset=utf-8")
                    disp = f"attachment; filename*=UTF-8''{quote(path.name)}"
                    self._send(200, path.read_bytes(), ctype, {"Content-Disposition": disp})
                else:
                    self._error("nenalezeno", 404)
            except (BadRequest, ValueError) as e:
                self._error(str(e))

        # ---------------------------------------------------------------- POST
        def do_POST(self) -> None:
            if urlparse(self.path).path == "/api/external":
                # machine endpoint: its own bearer token, never the UI password
                if not _bearer_ok(self.headers.get("Authorization", ""), feed_token):
                    self._error("neautorizováno", 401)
                    return
                try:
                    snap = save_external(runner.data, json.loads(self._body(EXT_MAX_BODY) or b"{}"))
                    self._json({"ok": True, "runs": len(snap["runs"])})
                except (BadRequest, json.JSONDecodeError) as e:
                    self._error(str(e))
                return
            if not self._authorized():
                return
            if self.headers.get("X-Grizly") != "1":
                self._error("chybí hlavička X-Grizly", 403)
                return
            url = urlparse(self.path)
            try:
                if url.path == "/api/run":
                    body = json.loads(self._body(100_000) or b"{}")
                    action = str(body.get("action") or "")
                    argv = build_argv(runner.data, action, body.get("params") or {})
                    job = runner.start(action, argv)
                    self._json({"job": asdict(job)})
                elif url.path == "/api/stop":
                    self._json({"stopped": runner.stop()})
                elif url.path == "/api/upload":
                    name = parse_qs(url.query).get("name", [""])[0]
                    if not CSV_NAME.match(name):
                        raise BadRequest("nahrát jde jen .csv s jednoduchým názvem")
                    data = self._body(MAX_UPLOAD)
                    target = runner.data / name
                    overwrite = parse_qs(url.query).get("overwrite", [""])[0] == "1"
                    if target.exists() and not overwrite:
                        raise BadRequest(f"{name} už existuje — zaškrtni přepsat")
                    if target.exists():
                        backup = target.with_name(
                            f"{target.stem}.before-upload-{datetime.now():%Y%m%d-%H%M%S}.csv")
                        target.replace(backup)
                    tmp = target.with_suffix(".upload.tmp")
                    tmp.write_bytes(data)
                    tmp.replace(target)
                    self._json({"saved": name, "size": len(data)})
                else:
                    self._error("nenalezeno", 404)
            except (BadRequest, json.JSONDecodeError) as e:
                self._error(str(e))

    return Handler


def serve(host: str, port: int, profile_name: str | None, data: Path | None = None) -> int:
    password = os.environ.get("GRIZLY_UI_PASSWORD", "").strip().strip("\"'")
    if len(password) < 12:
        raise RuntimeError("GRIZLY_UI_PASSWORD must be set (at least 12 characters): "
                           "the UI can start paid runs and serves client data")
    user = os.environ.get("GRIZLY_UI_USER", "").strip() or "peakflow"
    data = (data or Path.cwd()).resolve()
    page = (Path(__file__).with_name("webui.html")).read_bytes()
    runner = Runner(data)
    feed_token = os.environ.get("GRIZLY_FEED_TOKEN", "").strip()
    export_token = os.environ.get("GRIZLY_EXPORT_TOKEN", "").strip()
    handler = make_handler(runner, user, password, profile_name, page, feed_token, export_token)
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    print(f"grizly UI on http://{host}:{port}  (user {user}, data {data})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        runner.stop()
        httpd.server_close()
    return 0

"""Web UI: progress feed of runs started outside the UI (POST /api/external). Offline."""

import base64
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from grizly import webui

TOKEN = "feed-token-0123456789abcdef"


def snapshot(**over: object) -> dict[str, object]:
    run = {
        "id": "2026-12-01-cz",
        "status": "running",
        "title": "CZ celá země",
        "step": "enrich CZ-52",
        "done": 517,
        "total": 1728,
        "ok": 120,
        "failed": 397,
        "eta_s": 3600,
        "rate_per_min": 20.2,
        "regions_done": 7,
        "regions_total": 12,
        "current": "DOPS s.r.o.",
        "logs": [
            {
                "name": "enrich-CZ-52",
                "status": "running",
                "text": "  [517/1728] DOPS s.r.o. q= 0.00\n",
            }
        ],
    }
    run.update(over)
    return {"source": "Hermes", "runs": [run]}


class Store(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_roundtrip_and_stale(self) -> None:
        webui.save_external(self.data, snapshot(), now=1000)
        s = webui.load_external(self.data, now=1100)
        assert s is not None
        self.assertFalse(s["stale"])
        r = s["runs"][0]
        self.assertEqual((r["done"], r["total"], r["status"]), (517, 1728, "running"))
        self.assertEqual(
            webui.external_log(self.data, r["logs"][0]["path"]).strip(),
            "[517/1728] DOPS s.r.o. q= 0.00",
        )
        self.assertTrue(webui.load_external(self.data, now=1000 + 400)["stale"])  # type: ignore[index]

    def test_rejects_bad_ids_paths_and_status(self) -> None:
        with self.assertRaises(webui.BadRequest):
            webui.save_external(self.data, snapshot(id="../etc"))
        with self.assertRaises(webui.BadRequest):
            webui.save_external(self.data, {"runs": "nope"})
        s = webui.save_external(
            self.data, snapshot(status="rm -rf", logs=[{"name": "../x", "text": "x"}])
        )
        self.assertEqual(s["runs"][0]["status"], "idle")
        self.assertEqual(s["runs"][0]["logs"], [])
        for bad in ("../state", "a--../b", "x"):
            with self.assertRaises(webui.BadRequest):
                webui.external_log(self.data, bad)

    def test_external_dir_is_not_a_data_file(self) -> None:
        webui.save_external(self.data, snapshot())
        self.assertEqual(
            [f for f in webui.list_files(self.data) if f["path"].startswith("external")], []
        )

    def test_long_log_is_cut(self) -> None:
        s = webui.save_external(
            self.data, snapshot(logs=[{"name": "big", "text": "x" * (webui.EXT_MAX_LOG + 500)}])
        )
        self.assertEqual(
            len(webui.external_log(self.data, s["runs"][0]["logs"][0]["path"])), webui.EXT_MAX_LOG
        )


class Server(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        handler = webui.make_handler(
            webui.Runner(self.data), "u", "secret-secret", None, b"<html>ok</html>", TOKEN
        )
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.basic = "Basic " + base64.b64encode(b"u:secret-secret").decode()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def req(
        self, path: str, auth: str | None, data: bytes | None = None
    ) -> tuple[int, dict[str, Any]]:
        r = urllib.request.Request(
            self.base + path, data=data, headers={"Authorization": auth} if auth else {}
        )
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_feed_needs_its_own_token(self) -> None:
        body = json.dumps(snapshot()).encode()
        self.assertEqual(self.req("/api/external", None, body)[0], 401)
        self.assertEqual(
            self.req("/api/external", self.basic, body)[0], 401
        )  # UI password is not enough
        self.assertEqual(self.req("/api/external", "Bearer wrong-token-xxxxxxxxxxxx", body)[0], 401)
        status, j = self.req("/api/external", f"Bearer {TOKEN}", body)
        self.assertEqual((status, j["runs"]), (200, 1))

    def test_state_shows_runs_and_log_needs_login(self) -> None:
        self.req("/api/external", f"Bearer {TOKEN}", json.dumps(snapshot()).encode())
        _, s = self.req("/api/state", self.basic)
        self.assertEqual(s["external"]["runs"][0]["title"], "CZ celá země")
        path = s["external"]["runs"][0]["logs"][0]["path"]
        self.assertEqual(self.req(f"/api/external/log?path={path}", None)[0], 401)
        self.assertIn("DOPS", self.req(f"/api/external/log?path={path}", self.basic)[1]["text"])

    def test_feed_off_without_token(self) -> None:
        h = webui.make_handler(webui.Runner(self.data), "u", "secret-secret", None, b"", "")
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), h)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            r = urllib.request.Request(
                f"http://127.0.0.1:{httpd.server_address[1]}/api/external",
                data=b"{}",
                headers={"Authorization": "Bearer "},
            )
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(r, timeout=10)
            self.assertEqual(e.exception.code, 401)
        finally:
            httpd.shutdown()
            httpd.server_close()


class Export(unittest.TestCase):
    EXPORT = "export-token-0123456789abcdef"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        (self.data / "out").mkdir()
        (self.data / "out" / "leady.csv").write_text("skore;nabidka\n1;x\n", encoding="utf-8")
        (self.data / "_archiv" / "2026-11" / "out").mkdir(parents=True)
        (self.data / "_archiv" / "2026-11" / "out" / "leady.csv").write_text(
            "old", encoding="utf-8"
        )
        (self.data / "grizly-cache").mkdir()
        (self.data / "grizly-cache" / "x.jsonl").write_text("{}", encoding="utf-8")
        (self.data / "logs").mkdir()
        (self.data / "logs" / "run.log").write_text("secret log", encoding="utf-8")
        h = webui.make_handler(
            webui.Runner(self.data), "u", "secret-secret", None, b"", TOKEN, self.EXPORT
        )
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), h)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def get(self, path: str, token: str) -> tuple[int, bytes]:
        r = urllib.request.Request(self.base + path, headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_lists_and_serves_data_files_only_with_export_token(self) -> None:
        self.assertEqual(self.get("/api/export/files", TOKEN)[0], 401)  # feed token can't read
        status, body = self.get("/api/export/files", self.EXPORT)
        self.assertEqual(status, 200)
        self.assertEqual(
            [f["path"] for f in json.loads(body)["files"]],
            ["_archiv/2026-11/out/leady.csv", "out/leady.csv"],
        )
        self.assertEqual(
            self.get("/api/export/file?path=_archiv/2026-11/out/leady.csv", self.EXPORT)[1], b"old"
        )
        status, body = self.get("/api/export/file?path=out/leady.csv", self.EXPORT)
        self.assertEqual((status, body), (200, b"skore;nabidka\n1;x\n"))
        for bad in ("logs/run.log", "../etc/passwd", "out/../logs/run.log", "grizly-cache/x.jsonl"):
            self.assertEqual(self.get(f"/api/export/file?path={bad}", self.EXPORT)[0], 400, bad)

    def test_off_without_token(self) -> None:
        h = webui.make_handler(webui.Runner(self.data), "u", "secret-secret", None, b"", TOKEN, "")
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), h)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            r = urllib.request.Request(
                f"http://127.0.0.1:{httpd.server_address[1]}/api/export/files",
                headers={"Authorization": "Bearer "},
            )
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(r, timeout=10)
            self.assertEqual(e.exception.code, 401)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()

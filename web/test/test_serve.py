import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge  # noqa: E402
import serve  # noqa: E402


class ServeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        build = root / "build"
        build.mkdir()
        for name, size in [("bootloader.bin", 10), ("partitions.bin", 20), ("firmware.bin", 30)]:
            (build / name).write_bytes(b"x" * size)
        (root / "boot_app0.bin").write_bytes(b"b" * 4)
        (build / "secret.txt").write_text("no")
        self.captures = root / "captures"
        self.state = serve.State({"papyrix": build}, root / "boot_app0.bin", self.captures)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), serve.make_handler(self.state))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def get(self, path):
        with urllib.request.urlopen(self.url + path, timeout=5) as r:
            return r.status, r.read()

    def post(self, path, body: bytes):
        req = urllib.request.Request(self.url + path, data=body, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())

    def test_manifest_lists_parts_with_c3_offsets(self):
        _, body = self.get("/api/builds")
        (b,) = json.loads(body)
        self.assertEqual(b["name"], "papyrix")
        self.assertEqual([(p["file"], p["offset"], p["scope"]) for p in b["parts"]], [
            ("bootloader.bin", 0x0, "full"), ("partitions.bin", 0x8000, "full"),
            ("boot_app0.bin", 0xE000, "app"), ("firmware.bin", 0x10000, "app")])

    def test_only_image_parts_are_downloadable(self):
        self.assertEqual(self.get("/api/builds/papyrix/firmware.bin"), (200, b"x" * 30))
        self.assertEqual(self.get("/api/builds/papyrix/boot_app0.bin")[1], b"bbbb")
        for bad in ["/api/builds/papyrix/secret.txt", "/api/builds/nope/firmware.bin", "/api/builds/papyrix/..%2Fsecret.txt"]:
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self.get(bad)
            self.assertEqual(cm.exception.code, 404, bad)

    def test_static_page_served(self):
        status, body = self.get("/index.html")
        self.assertEqual(status, 200)
        self.assertIn(b"Xtenia web harness", body)

    def test_captures_reject_traversal(self):
        self.assertEqual(self.post("/api/captures?name=frames/a.png", b"PNG")[0], 200)
        self.assertEqual((self.captures / "frames/a.png").read_bytes(), b"PNG")
        for bad in ["../x.png", "/etc/x", "a/../../x"]:
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self.post(f"/api/captures?name={bad}", b"x")
            self.assertEqual(cm.exception.code, 400, bad)

    def test_bridge_round_trip_through_a_polling_page(self):
        def page():
            _, body = self.get("/api/bridge/poll?wait=5&connected=1")
            cmd = json.loads(body)
            self.post("/api/bridge/result", json.dumps(
                {"id": cmd["id"], "ok": True, "result": {"lines": [f"echo {cmd['line']}"], "matched": True}}).encode())

        t = threading.Thread(target=page)
        t.start()
        res = bridge.run(self.url, {"op": "send", "line": "ping"}, 3000)
        t.join()
        self.assertEqual(res["lines"], ["echo ping"])
        _, body = self.get("/api/bridge/status")
        self.assertEqual(json.loads(body)["connected"], "1")

    def test_disconnected_tab_does_not_take_device_work(self):
        self.state.queue.append({"id": "a", "op": "send"})
        self.assertIsNone(self.state.poll(0.2, {"connected": "0"}))
        self.assertEqual(self.state.poll(0.2, {"connected": "1"})["id"], "a")
        self.state.queue.append({"id": "b", "op": "reconnect"})
        self.assertEqual(self.state.poll(0.2, {"connected": "0"})["id"], "b")

    def test_bridge_times_out_without_a_page(self):
        res = self.state.submit({"op": "send"}, 0.2)
        self.assertFalse(res["ok"])
        self.assertIn("no browser tab", res["error"])
        self.assertEqual(len(self.state.queue), 0)

    def test_log_relay(self):
        self.post("/api/log", json.dumps({"lines": ["a", "b"]}).encode())
        _, body = self.get("/api/log?since=1")
        self.assertEqual(json.loads(body), {"next": 2, "lines": ["b"]})


if __name__ == "__main__":
    unittest.main()

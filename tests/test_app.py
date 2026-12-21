"""End-to-end tests: a real server on a free port, writing to a temporary folder."""
import http.client
import io
import json
import socket
import sys
import tempfile
import threading
import time
import unittest
import uuid
import zipfile
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app
import qr

TOKEN = "testtoken"


class TransferTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name) / "in"
        self.dest.mkdir()
        app.STATE = app.State({"token": TOKEN, "dest": str(self.dest), "port": 0, "unzip": True})
        self.server = app.Server(("127.0.0.1", 0), app.Handler)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def put(self, path, data, uid=None, size=None, offset=0, **extra):
        query = urlencode({"uid": uid or uuid.uuid4().hex, "path": path, "offset": offset,
                           "size": len(data) if size is None else size, **extra})
        status, body = self.request("PUT", f"/t/{TOKEN}/upload?{query}", data)
        return status, json.loads(body)

    def start_partial(self, uid, path, data, sent):
        """Announce the whole file but send only the first bytes, then go silent."""
        query = urlencode({"uid": uid, "path": path, "size": len(data), "offset": 0})
        sock = socket.create_connection(("127.0.0.1", self.port))
        self.addCleanup(sock.close)
        sock.sendall(f"PUT /t/{TOKEN}/upload?{query} HTTP/1.1\r\nHost: x\r\n"
                     f"Content-Length: {len(data)}\r\n\r\n".encode() + data[:sent])
        deadline = time.time() + 5
        part = self.dest / app.INCOMING / f"{uid}.part"
        while time.time() < deadline and not (part.exists() and part.stat().st_size == sent):
            time.sleep(0.02)
        return sock

    def received(self, uid):
        return json.loads(self.request("GET", f"/t/{TOKEN}/status?uid={uid}")[1])["received"]

    def test_pages_and_access(self):
        self.assertIn(b"Send to PC", self.request("GET", f"/t/{TOKEN}")[1])
        self.assertIn(b"Destination folder", self.request("GET", "/")[1])
        self.assertEqual(self.request("GET", "/t/wrong")[0], 403)
        self.assertEqual(self.request("PUT", "/t/wrong/upload", b"x")[0], 403)
        self.assertEqual(self.request("GET", "/api/state")[0], 403)
        headers = {"X-Token": TOKEN}
        self.assertEqual(self.request("GET", "/api/state", headers=headers)[0], 200)
        headers["Host"] = "evil.example"
        self.assertEqual(self.request("GET", "/api/state", headers=headers)[0], 403)

    def test_file_date_and_no_overwrite(self):
        self.put("a.jpg", b"first", mtime=1_600_000_000_000)
        self.assertEqual(self.put("a.jpg", b"second")[1]["saved"], "a (2).jpg")
        self.assertEqual((self.dest / "a.jpg").read_bytes(), b"first")
        self.assertAlmostEqual((self.dest / "a.jpg").stat().st_mtime, 1_600_000_000, delta=2)

    def test_invalid_date_is_ignored(self):
        self.assertTrue(self.put("a.txt", b"x", mtime="inf")[1]["done"])

    def test_folder_and_empty_file(self):
        self.put("Trip/Day 1/été.txt", b"")
        self.assertEqual((self.dest / "Trip/Day 1/été.txt").read_bytes(), b"")

    def test_hostile_paths_stay_inside(self):
        for path in ("../../x.txt", "..\\..\\x.txt", "C:\\Windows\\x.txt", "/etc/x.txt", "CON.txt", "a<b>:c?.txt"):
            saved = (self.dest / self.put(path, b"x")[1]["saved"]).resolve()
            self.assertIn(self.dest.resolve(), saved.parents)
            self.assertTrue(saved.exists())

    def test_chunks(self):
        data, uid, offset, reply = bytes(range(256)) * 12000, uuid.uuid4().hex, 0, {}
        while not reply.get("done"):
            _, reply = self.put("big.mov", data[offset:offset + 1_000_000], uid, len(data), offset)
            offset = reply["received"]
        self.assertEqual((self.dest / "big.mov").read_bytes(), data)

    def test_resume_after_cut(self):
        data, uid = bytes(range(256)) * 12000, uuid.uuid4().hex
        self.start_partial(uid, "cut.mov", data, 1_000_000).close()
        self.assertEqual(self.received(uid), 1_000_000)
        status, reply = self.put("cut.mov", data[500:], uid, len(data), 500)
        self.assertEqual((status, reply["received"]), (409, 1_000_000))
        self.assertTrue(self.put("cut.mov", data[1_000_000:], uid, len(data), 1_000_000)[1]["done"])
        self.assertEqual((self.dest / "cut.mov").read_bytes(), data)

    def test_resume_takes_over_silent_connection(self):
        data, uid = bytes(3_000_000), uuid.uuid4().hex
        self.start_partial(uid, "silent.mov", data, 1_000_000)
        start = time.time()
        self.assertEqual(self.received(uid), 1_000_000)
        self.assertLess(time.time() - start, 3)

    def test_cancel(self):
        uid = uuid.uuid4().hex
        self.start_partial(uid, "x.mov", bytes(3_000_000), 1_000_000)
        self.assertEqual(self.request("DELETE", f"/t/{TOKEN}/upload?uid={uid}")[0], 200)
        self.assertFalse((self.dest / app.INCOMING / f"{uid}.part").exists())

    def make_zip(self, files):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for name, content in files.items():
                z.writestr(name, content)
        return bytearray(buf.getvalue())

    def test_zip_is_extracted(self):
        self.put("Project.zip", self.make_zip({"Project/a.txt": "hi", "__MACOSX/Project/._a.txt": "x"}))
        self.assertEqual((self.dest / "Project/a.txt").read_text(), "hi")
        self.assertFalse((self.dest / "Project.zip").exists())

    def test_hostile_zip_stays_inside(self):
        self.put("evil.zip", self.make_zip({"../../x.txt": "x", "ok.txt": "y"}))
        self.assertTrue((self.dest / "evil/x.txt").exists())
        self.assertFalse((self.dest.parent / "x.txt").exists())

    def test_damaged_zip_is_kept(self):
        data = self.make_zip({"a.txt": "hello " * 5000})
        data[35:60] = b"\xff" * 25  # valid directory, corrupted compressed data (zlib.error)
        self.assertTrue(self.put("bad.zip", bytes(data))[1]["done"])
        self.assertEqual((self.dest / "bad.zip").read_bytes(), bytes(data))
        self.assertFalse((self.dest / "bad").exists())


class QrTest(unittest.TestCase):
    def test_sizes(self):
        for length, modules in ((14, 21), (15, 25), (42, 29), (106, 41)):
            self.assertEqual(len(qr.make("x" * length)), modules)
        with self.assertRaises(ValueError):
            qr.make("x" * 107)


if __name__ == "__main__":
    unittest.main()

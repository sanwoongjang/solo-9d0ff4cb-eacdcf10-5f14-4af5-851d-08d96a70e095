"""区间核对与网页写块、后台打洞交错的并发一致性测试。

验证:
  * 核对进行中,范围内的写块/打洞会等待核对结束,返回的快照自洽;
  * 范围外的读写不受核对影响、立即完成;
  * 打洞把占盘零块变成洞后再核对,分类随之变化且读回仍为零;
  * 通过 Flask HTTP 栈走完整接口(/api/audit、PUT /api/blocks、reclaim)。
"""

import os
import sys
import tempfile
import threading
import time
import unittest

BLOCK = 4096
TMP = tempfile.mkdtemp(prefix="reclaim-audit-")
IMAGE = os.path.join(TMP, "disk.img")

# 48 块:0..9 非零,10..29 写零占盘,30..47 非零
with open(IMAGE, "wb") as f:
    for b in range(48):
        if 10 <= b < 30:
            f.write(b"\x00" * BLOCK)
        else:
            f.write(bytes([(b % 255) + 1]) * BLOCK)

os.environ["IMAGE_PATH"] = IMAGE
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
_deps = os.environ.get("TEST_DEPS")
if _deps:
    sys.path.insert(0, _deps)

import app as webapp  # noqa: E402
import core  # noqa: E402
from core import AllocationUnsupportedError  # noqa: E402


class AuditInterleaveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        webapp.app.config["TESTING"] = True
        cls.client = webapp.app.test_client()
        try:
            webapp.image.allocation_map()
        except AllocationUnsupportedError as exc:
            raise unittest.SkipTest(f"文件系统不支持分配信息: {exc}")

    def _wait_state(self, want, timeout=10):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = self.client.get("/api/status").get_json()
            if last["state"] == want:
                return last
            time.sleep(0.02)
        self.fail(f"等不到 {want},最后 {last}")

    def test_audit_basic_http_ranges(self):
        r = self.client.get("/api/audit?start=0&count=48")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        body = r.get_json()
        self.assertEqual(body["summary"]["nonzero"], 28)
        self.assertEqual(body["summary"]["zero_allocated"], 20)
        self.assertEqual(body["summary"]["hole"], 0)
        classes = {b["block"]: b["class"] for b in body["blocks"]}
        self.assertEqual(classes[10], "zero_allocated")
        self.assertEqual(classes[0], "nonzero")
        # 区间连续性:10..29 合并为一段
        zero_runs = [g for g in body["ranges"] if g["class"] == "zero_allocated"]
        self.assertEqual(zero_runs, [{"class": "zero_allocated", "start": 10, "end": 29, "count": 20}])

    def test_audit_validation_http(self):
        self.assertEqual(self.client.get("/api/audit?start=0&count=257").status_code, 400)
        self.assertEqual(self.client.get("/api/audit?start=0&count=0").status_code, 400)
        self.assertEqual(self.client.get("/api/audit?start=47&count=2").status_code, 400)
        self.assertEqual(self.client.get("/api/audit?start=abc").status_code, 400)

    def test_audit_concurrent_with_write_inside_and_outside(self):
        entered = threading.Event()
        release = threading.Event()
        original = webapp.image.read_range

        def slow_read(start, count):
            if start == 10 and count == 10:
                entered.set()
                release.wait(timeout=10)
            return original(start, count)

        webapp.image.read_range = slow_read
        errors = []
        try:
            def do_audit():
                try:
                    r = self.client.get("/api/audit?start=10&count=10")
                    self.assertEqual(r.status_code, 200)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            t = threading.Thread(target=do_audit)
            t.start()
            self.assertTrue(entered.wait(timeout=5))

            # 范围内写块:块锁被核对持有,应阻塞,不能立即完成
            done_in = threading.Event()
            def write_inside():
                rr = self.client.put(
                    "/api/blocks/12?policy=wait", data=bytes([0x77]) * BLOCK
                )
                self.assertEqual(rr.status_code, 200)
                done_in.set()
            ti = threading.Thread(target=write_inside)
            ti.start()
            time.sleep(0.3)
            self.assertFalse(done_in.is_set(), "范围内写块不应在核对结束前完成")

            # 范围外写块:立即完成且读得回
            ro = self.client.put(
                "/api/blocks/2?policy=wait", data=bytes([0x88]) * BLOCK
            )
            self.assertTrue(ro.get_json()["readback_ok"])
            self.assertEqual(
                self.client.get("/api/blocks/2?raw=1").data,
                bytes([0x88]) * BLOCK,
            )

            release.set()
            ti.join(timeout=10)
            t.join(timeout=10)
            self.assertTrue(done_in.is_set())
            self.assertEqual(errors, [])
            # 范围内写入最终落盘、可读回
            self.assertEqual(
                self.client.get("/api/blocks/12?raw=1").data,
                bytes([0x77]) * BLOCK,
            )
        finally:
            release.set()
            webapp.image.read_range = original

        # 写入后再核对:块 12 变为非零
        r = self.client.get("/api/audit?start=10&count=10")
        body = r.get_json()
        classes = {b["block"]: b["class"] for b in body["blocks"]}
        self.assertEqual(classes[12], "nonzero")
        self.assertEqual(classes[10], "zero_allocated")

    def test_audit_interleaved_with_background_punch(self):
        # 先恢复块 12 的零内容(上一用例改写了它)
        self.client.put("/api/blocks/12?policy=wait", data=b"\x00" * BLOCK)

        # 跑一次完整整理:打洞 10..29(块 12 已重新写零,仍会被识别)
        before = self.client.get("/api/audit?start=0&count=48").get_json()
        self.client.post("/api/reclaim/start?policy=wait")
        self._wait_state("paused")
        self.client.post("/api/reclaim/resume")
        done = self._wait_state("done")
        self.assertEqual(done["failed"], [])

        after = self.client.get("/api/audit?start=0&count=48").get_json()
        # 原来的 20 个占盘零块现在全部是洞;非零块不受影响
        self.assertEqual(after["summary"]["hole"], 20)
        self.assertEqual(after["summary"]["zero_allocated"], 0)
        self.assertEqual(after["summary"]["nonzero"], 28)
        classes = {b["block"]: b["class"] for b in after["blocks"]}
        for b in range(10, 30):
            self.assertEqual(classes[b], "hole")
        # 洞读回仍为零,表观长度不变
        self.assertEqual(
            self.client.get("/api/blocks/15?raw=1").data, b"\x00" * BLOCK
        )
        st = self.client.get("/api/status").get_json()
        self.assertEqual(st["image_size"], 48 * BLOCK)
        self.assertLess(st["allocated_bytes"], before["summary"] and 48 * BLOCK)

    def test_audit_seek_hole_degraded_over_http(self):
        original = core._fiemap_extents
        def bad_fiemap(path, sync=True):
            raise OSError(95, "Operation not supported")
        core._fiemap_extents = bad_fiemap
        try:
            r = self.client.get("/api/audit?start=0&count=10")
            self.assertEqual(r.status_code, 200)
            body = r.get_json()
            self.assertEqual(body["allocation_source"], "seek_hole")
            self.assertTrue(body["degraded"])
            s = self.client.get("/api/status").get_json()
            self.assertTrue(s["allocation_supported"])
            self.assertTrue(s["allocation_degraded"])
        finally:
            core._fiemap_extents = original

    def test_audit_unsupported_returns_501_over_http(self):
        original_fiemap = core._fiemap_extents
        original_seek = core._seek_data_map
        def bad_fiemap(path, sync=True):
            raise OSError(95, "not supported")
        def bad_seek(path, size):
            raise OSError(6, "no device")
        core._fiemap_extents = bad_fiemap
        core._seek_data_map = bad_seek
        try:
            r = self.client.get("/api/audit?start=0&count=10")
            self.assertEqual(r.status_code, 501)
            body = r.get_json()
            self.assertFalse(body["allocation_supported"])
            self.assertIn("FIEMAP", body["error"])
            s = self.client.get("/api/status").get_json()
            self.assertFalse(s["allocation_supported"])
            self.assertIsNotNone(s["allocation_error"])
            # 镜像仍可读写
            self.assertEqual(
                self.client.get("/api/blocks/0?raw=1").status_code, 200
            )
        finally:
            core._fiemap_extents = original_fiemap
            core._seek_data_map = original_seek

    def test_audit_while_reclaim_paused_still_works(self):
        # 暂停态不持块锁,核对应立即返回
        st = self.client.get("/api/status").get_json()
        if st["state"] in ("scanning", "reclaiming", "paused"):
            self.client.post("/api/reclaim/cancel")
            self._wait_state("canceled")
        # 洞再扫描仍识别为零块;启动后停在暂停点
        self.client.post("/api/reclaim/start?policy=wait")
        self._wait_state("paused")
        r = self.client.get("/api/audit?start=10&count=5")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(all(b["class"] == "hole" for b in r.get_json()["blocks"]))
        self.client.post("/api/reclaim/cancel")
        self._wait_state("canceled")


if __name__ == "__main__":
    unittest.main(verbosity=2)

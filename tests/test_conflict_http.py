"""HTTP 路径下的冲突策略与释放失败标记测试。

通过 Flask test_client 走完整 HTTP 栈,并向核心对象注入
慢打洞 / 失败打洞,分别验证:
  * skip 策略:块正在整理时写入立即跳过并登记跳过块,其他块先写;
  * wait 策略:等待整理结束后写入,数据读得回;
  * 释放失败:API 返回失败块号与错误,镜像仍可读写。
"""

import os
import sys
import tempfile
import threading
import time
import unittest

BLOCK = 4096
TMP = tempfile.mkdtemp(prefix="reclaim-conflict-")
IMAGE = os.path.join(TMP, "disk.img")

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
from core import PunchHoleError  # noqa: E402


class ConflictHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        webapp.app.config["TESTING"] = True
        cls.client = webapp.app.test_client()

    def _wait_state(self, want, timeout=10):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = self.client.get("/api/status").get_json()
            if last["state"] == want:
                return last
            time.sleep(0.02)
        self.fail(f"等不到 {want},最后 {last}")

    def setUp(self):
        # 先等任务空闲/取消,再恢复原始打洞,避免取消动作跑在被替换的实现上
        st = self.client.get("/api/status").get_json()
        if st["state"] in ("scanning", "paused", "reclaiming"):
            self.client.post("/api/reclaim/cancel")
            self._wait_state("canceled")
        if hasattr(self, "_orig_punch"):
            webapp.image.punch_block = self._orig_punch
        else:
            self._orig_punch = webapp.image.punch_block

    def test_skip_conflict_over_http(self):
        started = threading.Event()
        release = threading.Event()
        orig = self._orig_punch

        def slow(fd, block_no):
            if block_no == 10:
                started.set()
                release.wait(timeout=10)
            return orig(fd, block_no)

        webapp.image.punch_block = slow
        try:
            r = self.client.post("/api/reclaim/start?policy=skip")
            self.assertEqual(r.status_code, 200)
            self._wait_state("paused")
            self.client.post("/api/reclaim/resume")
            self.assertTrue(started.wait(timeout=10))

            # 块 10 正在整理:skip 立即跳过
            r = self.client.put(
                "/api/blocks/10?policy=skip", data=bytes([0x99]) * BLOCK
            )
            body = r.get_json()
            self.assertEqual(r.status_code, 200)
            self.assertFalse(body["written"])
            self.assertTrue(body["skipped"])
            self.assertIn(10, self.client.get("/api/status").get_json()["skipped_blocks"])

            # 其他块先写,成功且读得回
            r = self.client.put("/api/blocks/3?policy=skip", data=bytes([0x99]) * BLOCK)
            self.assertTrue(r.get_json()["written"])
            self.assertEqual(
                self.client.get("/api/blocks/3?raw=1").data,
                bytes([0x99]) * BLOCK,
            )
        finally:
            release.set()
            webapp.image.punch_block = self._orig_punch
        done = self._wait_state("done")
        self.assertEqual(done["failed"], [])
        self.assertIn(10, done["skipped_blocks"])

    def test_wait_conflict_over_http(self):
        started = threading.Event()
        release = threading.Event()
        orig = self._orig_punch

        def slow(fd, block_no):
            if block_no == 10:
                started.set()
                release.wait(timeout=10)
            return orig(fd, block_no)

        webapp.image.punch_block = slow
        try:
            self.client.post("/api/reclaim/start?policy=wait")
            self._wait_state("paused")
            self.client.post("/api/reclaim/resume")
            self.assertTrue(started.wait(timeout=10))

            # wait:阻塞到块 10 整理完再写
            r = self.client.put(
                "/api/blocks/10?policy=wait", data=bytes([0x77]) * BLOCK
            )
            body = r.get_json()
            self.assertTrue(body["written"])
            self.assertTrue(body["readback_ok"])
        finally:
            release.set()
            webapp.image.punch_block = self._orig_punch
        self._wait_state("done")
        self.assertEqual(
            self.client.get("/api/blocks/10?raw=1").data,
            bytes([0x77]) * BLOCK,
        )

    def test_punch_failure_marked_and_image_still_rw(self):
        def boom(fd, block_no):
            raise PunchHoleError(28, "No space left on device")

        webapp.image.punch_block = boom
        try:
            self.client.post("/api/reclaim/start?policy=wait")
            self._wait_state("paused")
            self.client.post("/api/reclaim/resume")
            done = self._wait_state("done")

            failed_nos = sorted(x["block"] for x in done["failed"])
            self.assertEqual(failed_nos, list(range(10, 30)))
            self.assertTrue(all("ENOSPC" in x["error"] for x in done["failed"]))

            # 镜像仍可读写
            self.assertEqual(self.client.get("/api/blocks/15?raw=1").data, b"\x00" * BLOCK)
            r = self.client.put("/api/blocks/15?policy=wait", data=bytes([0x12]) * BLOCK)
            self.assertTrue(r.get_json()["readback_ok"])
            self.assertEqual(
                self.client.get("/api/blocks/15?raw=1").data,
                bytes([0x12]) * BLOCK,
            )
        finally:
            webapp.image.punch_block = self._orig_punch


if __name__ == "__main__":
    unittest.main(verbosity=2)

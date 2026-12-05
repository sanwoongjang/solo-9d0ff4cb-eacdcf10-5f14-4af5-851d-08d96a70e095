"""Flask 层测试:HTTP 读写、回读校验、整理全流程与状态字段。"""

import os
import sys
import tempfile
import time
import unittest

BLOCK = 4096
TMP = tempfile.mkdtemp(prefix="reclaim-web-")
IMAGE = os.path.join(TMP, "disk.img")

# 先造镜像再导入 app(app 导入时即绑定镜像路径)
with open(IMAGE, "wb") as f:
    for b in range(40):
        if 10 <= b < 30:
            f.write(b"\x00" * BLOCK)
        else:
            f.write(bytes([(b % 200) + 1]) * BLOCK)  # 1..200,保证非零

os.environ["IMAGE_PATH"] = IMAGE
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
# 隔离模式(-I)忽略 PYTHONPATH,显式加入本机依赖目录(容器内无需此行)
_deps = os.environ.get("TEST_DEPS")
if _deps:
    sys.path.insert(0, _deps)

import app as webapp  # noqa: E402


class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        webapp.app.config["TESTING"] = True
        cls.client = webapp.app.test_client()

    def _wait_state(self, state, timeout=5):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = self.client.get("/api/status").get_json()
            if last["state"] == state:
                return last
            time.sleep(0.02)
        self.fail(f"等不到状态 {state},当前 {last}")

    def test_01_status_and_read(self):
        r = self.client.get("/api/status")
        self.assertEqual(r.status_code, 200)
        s = r.get_json()
        self.assertEqual(s["image_size"], 40 * BLOCK)
        self.assertEqual(s["total_blocks"], 40)
        self.assertIn("allocated_bytes", s)
        self.assertIn("skipped_blocks", s)

        r = self.client.get("/api/blocks/10")
        self.assertTrue(r.get_json()["all_zero"])
        r = self.client.get("/api/blocks/0")
        self.assertFalse(r.get_json()["all_zero"])

        # 原始二进制长度恰为 4 KiB
        r = self.client.get("/api/blocks/0?raw=1")
        self.assertEqual(len(r.data), BLOCK)

        # 越界
        self.assertEqual(self.client.get("/api/blocks/999").status_code, 404)

    def test_02_write_and_readback(self):
        payload = bytes([0x5A]) * BLOCK
        r = self.client.put("/api/blocks/5?policy=wait", data=payload)
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["written"])
        self.assertTrue(body["readback_ok"])
        # 真的读得回
        self.assertEqual(
            self.client.get("/api/blocks/5?raw=1").data, payload
        )

        # 长度非法
        r = self.client.put("/api/blocks/5", data=b"x")
        self.assertEqual(r.status_code, 400)

    def test_03_full_reclaim_flow(self):
        before = self.client.get("/api/status").get_json()["allocated_bytes"]

        r = self.client.post("/api/reclaim/start?policy=wait")
        self.assertEqual(r.status_code, 200)
        s = self._wait_state("paused")
        self.assertEqual(s["zero_block_count"], 20)
        # 暂停点处尚未释放,占用不变
        self.assertEqual(
            self.client.get("/api/status").get_json()["allocated_bytes"],
            before,
        )

        # 暂停期间其他块照常读写
        payload = bytes([0xC3]) * BLOCK
        r = self.client.put("/api/blocks/2?policy=wait", data=payload)
        self.assertTrue(r.get_json()["readback_ok"])
        self.assertEqual(
            self.client.get("/api/blocks/2?raw=1").data, payload
        )

        r = self.client.post("/api/reclaim/resume")
        self.assertEqual(r.status_code, 200)
        s = self._wait_state("done")
        self.assertEqual(s["reclaimed_count"], 20)

        st = self.client.get("/api/status").get_json()
        # 表观长度不变,实际占用下降 20 块
        self.assertEqual(st["image_size"], 40 * BLOCK)
        self.assertEqual(before - st["allocated_bytes"], 20 * BLOCK)
        # 零块位置读回仍为零(洞)
        self.assertEqual(
            self.client.get("/api/blocks/20?raw=1").data,
            b"\x00" * BLOCK,
        )
        # 未改写非零块内容不变
        self.assertEqual(
            self.client.get("/api/blocks/39?raw=1").data,
            bytes([(39 % 200) + 1]) * BLOCK,
        )

    def test_04_skip_policy_over_http(self):
        # 上一轮已把 10..29 打成洞;洞读为零,重新扫描仍会命中。
        # 对洞再打洞是幂等操作,不应产生失败块。
        self._wait_state("done")
        r = self.client.post("/api/reclaim/start?policy=skip")
        self.assertEqual(r.status_code, 200)
        s = self._wait_state("paused")
        self.assertEqual(s["zero_block_count"], 20)
        self.client.post("/api/reclaim/resume")
        s = self._wait_state("done")
        self.assertEqual(s["reclaimed_count"], 20)
        self.assertEqual(s["failed"], [])

    def test_05_index_page(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("RAW", r.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)

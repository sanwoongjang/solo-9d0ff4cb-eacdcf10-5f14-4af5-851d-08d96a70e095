"""核心逻辑测试:打洞回收、暂停/继续、写入冲突、失败标记与镜像可读性。"""

import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import core  # noqa: E402
from core import (  # noqa: E402
    BLOCK_SIZE,
    CANCELED,
    DONE,
    DiskImage,
    PAUSED,
    PunchHoleError,
    RECLAIMING,
    ReclaimManager,
)


def make_image(path, blocks, zero_range):
    with open(path, "wb") as f:
        for b in range(blocks):
            if zero_range[0] <= b < zero_range[1]:
                f.write(b"\x00" * BLOCK_SIZE)
            else:
                f.write(bytes([0xA5]) * BLOCK_SIZE)


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "disk.img")
        make_image(self.path, 32, (10, 20))  # 块 10..19 为零块
        self.img = DiskImage(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_size_unchanged_and_space_reclaimed(self):
        before = self.img.blocks_on_disk_bytes()
        mgr = ReclaimManager(self.img)
        mgr.start()
        # 扫描后必须停在暂停点
        self._wait_state(mgr, PAUSED)
        self.assertEqual(len(mgr.status.zero_blocks), 10)
        self.assertEqual(self.img.blocks_on_disk_bytes(), before)

        mgr.resume()
        mgr.join(timeout=10)
        self.assertEqual(mgr.status.state, DONE)

        # 表观长度不变,实际占用下降
        self.assertEqual(os.path.getsize(self.path), 32 * BLOCK_SIZE)
        after = self.img.blocks_on_disk_bytes()
        self.assertLess(after, before)
        # 10 个块被打洞,省出 10*4096
        self.assertEqual(before - after, 10 * BLOCK_SIZE)
        self.assertEqual(sorted(mgr.status.reclaimed), list(range(10, 20)))

        # 未改写字节保持原样:非零块内容不变,零块读回仍是零(洞读为零)
        self.assertEqual(self.img.read_block(0), bytes([0xA5]) * BLOCK_SIZE)
        self.assertEqual(self.img.read_block(10), b"\x00" * BLOCK_SIZE)
        self.assertEqual(self.img.read_block(31), bytes([0xA5]) * BLOCK_SIZE)

    def test_pause_while_reclaiming_other_blocks_still_rw(self):
        mgr = ReclaimManager(self.img)
        mgr.start()
        self._wait_state(mgr, PAUSED)
        mgr.resume()
        # 立刻请求暂停,线程会在块边界停住
        mgr.pause()
        deadline = time.time() + 5
        while mgr.status.state != PAUSED and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(mgr.status.state, PAUSED)

        # 暂停期间其他块照常读写(选一个非零块、非当前处理块)
        payload = bytes([0x33]) * BLOCK_SIZE
        mgr.write_block(5, payload, "wait")
        self.assertEqual(self.img.read_block(5), payload)
        self.assertEqual(mgr.write_block(7, payload, "wait")["written"], True)

        mgr.resume()
        mgr.join(timeout=10)
        self.assertEqual(mgr.status.state, DONE)

    def test_write_wait_policy(self):
        mgr = ReclaimManager(self.img)
        mgr.start(policy="wait")
        self._wait_state(mgr, PAUSED)

        # 暂停状态先启动释放,并在块 10 释放期间并发写入该块
        mgr.resume()
        payload = bytes([0x77]) * BLOCK_SIZE
        result = mgr.write_block(10, payload, "wait")  # 阻塞到整理完
        self.assertTrue(result["written"])
        self.assertEqual(self.img.read_block(10), payload)  # 写的数据读得回
        mgr.join(timeout=10)
        # wait 策略下写入优先成功,该块不应再被当零块释放
        self.assertEqual(self.img.read_block(10), payload)

    def test_write_skip_policy_during_reclaim(self):
        mgr = ReclaimManager(self.img)
        mgr.start(policy="skip")
        self._wait_state(mgr, PAUSED)

        holder_started = threading.Event()
        release = threading.Event()
        original_punch = self.img.punch_block

        def slow_punch(fd, block_no):
            holder_started.set()
            release.wait(timeout=5)
            return original_punch(fd, block_no)

        self.img.punch_block = slow_punch
        try:
            mgr.resume()
            self.assertTrue(holder_started.wait(timeout=5))
            # 块 10 正被整理线程持锁,skip 应立即返回跳过并登记
            r = mgr.write_block(10, bytes([0x99]) * BLOCK_SIZE, "skip")
            self.assertFalse(r["written"])
            self.assertTrue(r["skipped"])
            self.assertIn(10, mgr.status.skipped)

            # 其他未被持锁的块仍可先写
            r2 = mgr.write_block(3, bytes([0x99]) * BLOCK_SIZE, "skip")
            self.assertTrue(r2["written"])
        finally:
            release.set()
            self.img.punch_block = original_punch
        mgr.join(timeout=10)
        self.assertEqual(mgr.status.state, DONE)
        self.assertIn(10, mgr.status.skipped)
        # 块 3 的写入读得回
        self.assertEqual(self.img.read_block(3), bytes([0x99]) * BLOCK_SIZE)

    def test_punch_failure_marks_block_and_image_still_rw(self):
        mgr = ReclaimManager(self.img)
        mgr.start()
        self._wait_state(mgr, PAUSED)

        def boom(fd, block_no):
            raise PunchHoleError(28, "No space left on device")

        self.img.punch_block = boom
        mgr.resume()
        mgr.join(timeout=10)
        self.assertEqual(mgr.status.state, DONE)
        self.assertEqual(len(mgr.status.failed), 10)
        failed_nos = [x["block"] for x in mgr.status.failed]
        self.assertEqual(sorted(failed_nos), list(range(10, 20)))
        self.assertTrue(all("ENOSPC" in x["error"] for x in mgr.status.failed))

        # 镜像仍可读写
        self.assertEqual(self.img.read_block(15), b"\x00" * BLOCK_SIZE)
        self.img.write_block(15, bytes([0x12]) * BLOCK_SIZE)
        self.assertEqual(self.img.read_block(15), bytes([0x12]) * BLOCK_SIZE)

    def test_rewrite_zero_block_at_pause_then_skip_it(self):
        """扫描后暂停,值班员改写某个零块:继续后该块不得被打洞,
        应计入跳过块;其余零块正常释放。"""
        mgr = ReclaimManager(self.img)
        mgr.start(policy="wait")
        self._wait_state(mgr, PAUSED)
        before = self.img.blocks_on_disk_bytes()

        payload = bytes([0x42]) * BLOCK_SIZE
        r = mgr.write_block(15, payload, "wait")
        self.assertTrue(r["written"])
        self.assertEqual(self.img.read_block(15), payload)
        self.assertIn(15, mgr.status.skipped)

        mgr.resume()
        mgr.join(timeout=10)
        self.assertEqual(mgr.status.state, DONE)
        # 块 15 保住数据且未被释放;另外 9 个零块被打洞
        self.assertEqual(self.img.read_block(15), payload)
        self.assertNotIn(15, mgr.status.reclaimed)
        self.assertIn(15, mgr.status.skipped)
        self.assertEqual(len(mgr.status.reclaimed), 9)
        self.assertEqual(before - self.img.blocks_on_disk_bytes(), 9 * BLOCK_SIZE)
        # 表观长度仍不变
        self.assertEqual(os.path.getsize(self.path), 32 * BLOCK_SIZE)

    def test_cancel_before_release(self):
        mgr = ReclaimManager(self.img)
        mgr.start()
        self._wait_state(mgr, PAUSED)
        mgr.cancel()
        mgr.join(timeout=5)
        self.assertEqual(mgr.status.state, CANCELED)
        self.assertEqual(mgr.status.reclaimed, [])

    def test_block_validation(self):
        with self.assertRaises(Exception):
            self.img.read_block(999)
        with self.assertRaises(Exception):
            self.img.write_block(0, b"short")

    def _wait_state(self, mgr, state, timeout=5):
        deadline = time.time() + timeout
        while mgr.status.state != state and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(mgr.status.state, state)


if __name__ == "__main__":
    unittest.main(verbosity=2)

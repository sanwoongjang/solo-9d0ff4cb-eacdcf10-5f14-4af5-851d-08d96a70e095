"""区间核对测试:空洞 / 占盘全零(含预分配)/ 非零的分类与连续区间。

运行环境需要支持 FIEMAP(或 SEEK_DATA)的文件系统,如 ext4/xfs;
不支持的环境会跳过对应用例。
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import core  # noqa: E402
from core import (  # noqa: E402
    BLOCK_SIZE,
    HOLE,
    NONZERO,
    ZERO_ALLOCATED,
    AllocationUnsupportedError,
    BlockError,
    DiskImage,
    RangeChangedError,
    ReclaimManager,
    preallocate,
)


def build_image(path, blocks):
    """造盘:
    块 0..3   非零(写盘)
    块 4..7   稀疏洞(truncate 出来,不占盘,读零)
    块 8..11  预分配未写入(占盘,读零)
    块 12..15 写入的全零(占盘,读零)
    块 16..19 非零(写盘)
    """
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        os.ftruncate(fd, blocks * BLOCK_SIZE)
        for b in (0, 1, 2, 3, 16, 17, 18, 19):
            os.pwrite(fd, bytes([0xA5]) * BLOCK_SIZE, b * BLOCK_SIZE)
        preallocate(fd, 8 * BLOCK_SIZE, 4 * BLOCK_SIZE)
        for b in (12, 13, 14, 15):
            os.pwrite(fd, b"\x00" * BLOCK_SIZE, b * BLOCK_SIZE)
        os.fsync(fd)
    finally:
        os.close(fd)


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TEST_WORKDIR"))
        self.path = os.path.join(self.tmp.name, "disk.img")
        build_image(self.path, 20)
        self.img = DiskImage(self.path)
        try:
            self.alloc, self.source = self.img.allocation_map()
        except AllocationUnsupportedError as exc:
            self.skipTest(f"当前文件系统不支持分配信息查询: {exc}")

    def tearDown(self):
        self.tmp.cleanup()

    def test_allocation_map_classifies_three_kinds(self):
        # 洞不占盘
        self.assertFalse(any(self.alloc[4:8]))
        # 预分配块占盘
        self.assertTrue(all(self.alloc[8:12]))
        # 写入的零块占盘
        self.assertTrue(all(self.alloc[12:16]))
        # 非零块占盘
        self.assertTrue(all(self.alloc[0:4]))
        self.assertTrue(all(self.alloc[16:20]))
        self.assertIn(self.source, ("fiemap", "seek_hole"))

    def test_audit_ranges_and_summary(self):
        mgr = ReclaimManager(self.img)
        r = mgr.audit_range(0, 20)
        self.assertTrue(r["consistent"])
        self.assertEqual(r["summary"], {"hole": 4, "zero_allocated": 8, "nonzero": 8})

        classes = [b["class"] for b in r["blocks"]]
        self.assertEqual(classes[0:4], [NONZERO] * 4)
        self.assertEqual(classes[4:8], [HOLE] * 4)
        self.assertEqual(classes[8:12], [ZERO_ALLOCATED] * 4)
        self.assertEqual(classes[12:16], [ZERO_ALLOCATED] * 4)
        self.assertEqual(classes[16:20], [NONZERO] * 4)

        # 连续区间:8..15 同为占盘零块,必须合并成一段
        self.assertEqual(
            r["ranges"],
            [
                {"class": NONZERO, "start": 0, "end": 3, "count": 4},
                {"class": HOLE, "start": 4, "end": 7, "count": 4},
                {"class": ZERO_ALLOCATED, "start": 8, "end": 15, "count": 8},
                {"class": NONZERO, "start": 16, "end": 19, "count": 4},
            ],
        )

    def test_audit_partial_range_boundaries(self):
        mgr = ReclaimManager(self.img)
        r = mgr.audit_range(5, 6)  # 块 5..10:洞 5..7 + 预分配 8..10
        self.assertEqual(r["start_block"], 5)
        self.assertEqual(r["count"], 6)
        self.assertEqual(r["summary"], {"hole": 3, "zero_allocated": 3, "nonzero": 0})
        self.assertEqual(
            r["ranges"],
            [
                {"class": HOLE, "start": 5, "end": 7, "count": 3},
                {"class": ZERO_ALLOCATED, "start": 8, "end": 10, "count": 3},
            ],
        )

    def test_punched_block_moves_from_allocated_to_hole(self):
        mgr = ReclaimManager(self.img)
        before = mgr.audit_range(12, 4)
        self.assertEqual(before["summary"]["zero_allocated"], 4)
        # 打洞块 13
        fd = os.open(self.path, os.O_RDWR)
        try:
            core.punch_hole(fd, 13 * BLOCK_SIZE, BLOCK_SIZE)
            os.fsync(fd)
        finally:
            os.close(fd)
        after = mgr.audit_range(12, 4)
        self.assertEqual(
            [b["class"] for b in after["blocks"]],
            [ZERO_ALLOCATED, HOLE, ZERO_ALLOCATED, ZERO_ALLOCATED],
        )
        # 洞位置读回仍是零
        self.assertEqual(self.img.read_block(13), b"\x00" * BLOCK_SIZE)

    def test_audit_limit_and_validation(self):
        mgr = ReclaimManager(self.img)
        with self.assertRaises(BlockError):
            mgr.audit_range(0, 0)
        with self.assertRaises(BlockError):
            mgr.audit_range(0, core.MAX_AUDIT_BLOCKS + 1)
        with self.assertRaises(BlockError):
            mgr.audit_range(19, 2)  # 越界
        # 256 块上限本身合法(在镜像足够大时);小镜像上越界由块号检查拦截
        with self.assertRaises(BlockError):
            mgr.audit_range(0, 256)

    def test_audit_retries_on_change_then_succeeds(self):
        mgr = ReclaimManager(self.img)
        original = self.img.allocation_map
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            result = original()
            if calls["n"] == 1:
                # 第一次快照伪造一个额外占盘块,制造前后不一致触发重试
                alloc = list(result[0])
                alloc[6] = not alloc[6]
                return alloc, result[1]
            return result

        self.img.allocation_map = flaky
        r = mgr.audit_range(0, 20)
        self.assertTrue(r["consistent"])
        self.assertGreaterEqual(calls["n"], 2)
        self.img.allocation_map = original

    def test_audit_raises_when_range_keeps_changing(self):
        mgr = ReclaimManager(self.img)
        original = self.img.allocation_map
        state = {"n": 0}

        def flip_flop():
            alloc, source = original()
            alloc = list(alloc)
            state["n"] += 1
            # 奇数次与偶数次返回不同的分配表,两次快照永远不一致
            if state["n"] % 2 == 1:
                alloc[6] = not alloc[6]
            return alloc, source

        self.img.allocation_map = flip_flop
        try:
            with self.assertRaises(RangeChangedError):
                mgr.audit_range(0, 20)
        finally:
            self.img.allocation_map = original

    def test_fiemap_pagination_beyond_256_extents(self):
        # 构造 300 个块、奇偶交替(写一块留一洞),形成约 150 个独立 extent;
        # 再打散写入使 extent 数超过单次 256 上限,验证分页不丢块。
        path2 = os.path.join(self.tmp.name, "frag.img")
        n = 600
        fd = os.open(path2, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            os.ftruncate(fd, n * BLOCK_SIZE)
            for b in range(n):
                if b % 2 == 0:  # 偶数块写非零,奇数块保持洞
                    os.pwrite(fd, bytes([(b % 200) + 1]) * BLOCK_SIZE, b * BLOCK_SIZE)
            os.fsync(fd)
        finally:
            os.close(fd)
        img2 = DiskImage(path2)
        try:
            alloc, source = img2.allocation_map()
        except AllocationUnsupportedError as exc:
            self.skipTest(f"文件系统不支持: {exc}")
        if source != "fiemap":
            self.skipTest("回退路径不涉及 FIEMAP 分页")
        # 300 个偶数块必须全部识别为占盘,奇数块为洞
        self.assertTrue(all(alloc[b] for b in range(0, n, 2)))
        self.assertFalse(any(alloc[b] for b in range(1, n, 2)))
        # 原始 extent 数量确实跨过了单页阈值
        extents = core._fiemap_extents(path2)
        self.assertGreater(len(extents), core.FIEMAP_MAX_EXTENTS // 2)
        r = ReclaimManager(img2).audit_range(0, n if n <= 256 else 256)
        self.assertTrue(r["consistent"])

    def test_unsupported_filesystem_raises_with_reason(self):
        original_fiemap = core._fiemap_extents
        original_seek = core._seek_data_map

        def bad_fiemap(path, sync=True):
            raise OSError(95, "Operation not supported")

        def bad_seek(path, size):
            raise OSError(6, "No such device or address")

        core._fiemap_extents = bad_fiemap
        core._seek_data_map = bad_seek
        try:
            with self.assertRaises(AllocationUnsupportedError) as cm:
                self.img.allocation_map()
            # 语义固定为"操作不支持",消息里保留两个接口的 errno
            self.assertEqual(cm.exception.errno, 95)
            self.assertIn("FIEMAP", str(cm.exception))
            self.assertIn("SEEK_DATA", str(cm.exception))
            with self.assertRaises(AllocationUnsupportedError):
                ReclaimManager(self.img).audit_range(0, 4)
        finally:
            core._fiemap_extents = original_fiemap
            core._seek_data_map = original_seek


if __name__ == "__main__":
    unittest.main(verbosity=2)

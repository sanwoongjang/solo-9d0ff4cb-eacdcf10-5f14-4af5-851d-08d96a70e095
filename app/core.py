"""块级镜像整理的核心逻辑。

与 Web 框架解耦,便于单元测试。针对 RAW 镜像以 4 KiB 为单位:
  * 扫描全零块;
  * 通过 fallocate(FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE) 在原文件
    原地释放零块占用,镜像表观长度和未改写字节保持不变;
  * 整理可在扫描完成后、释放前暂停,并支持手动继续 / 取消;
  * 写入某块时若该块正在整理,可等待(wait)或跳过(skip);
  * 区间核对:同样读回全零的块,进一步区分稀疏洞(不占盘)、
    占盘全零块(含预分配未写入)与非零块,按连续区间输出。

分配信息优先用 Linux FIEMAP ioctl 获取;FIEMAP 不被底层文件系统支持时
回退到 lseek(SEEK_DATA/SEEK_HOLE);两者都不可用时抛出
AllocationUnsupportedError,由页面向值班员说明原因。
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import os
import threading
from dataclasses import dataclass, field

BLOCK_SIZE = 4096

# 值班核对一次最多 256 块
MAX_AUDIT_BLOCKS = 256

# 核对结果的三类标签
HOLE = "hole"
ZERO_ALLOCATED = "zero_allocated"
NONZERO = "nonzero"

# <linux/falloc.h>
FALLOC_FL_KEEP_SIZE = 0x01
FALLOC_FL_PUNCH_HOLE = 0x02

# <linux/falloc.h>:普通预分配(占盘但内容读为零)
FALLOC_FL_ALLOCATE = 0x00

# <linux/fiemap.h>
FIEMAP_FLAG_SYNC = 0x00000001
FIEMAP_EXTENT_LAST = 0x00000001
FIEMAP_MAX_EXTENTS = 256

_libc = ctypes.CDLL("libc.so.6", use_errno=True)
_libc.fallocate.argtypes = [
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_longlong,
    ctypes.c_longlong,
]
_libc.fallocate.restype = ctypes.c_int


class AllocationUnsupportedError(OSError):
    """底层文件系统无法提供块分配信息(FIEMAP 与 SEEK_DATA 均不可用)。"""


class RangeChangedError(Exception):
    """核对期间所选范围被并发改写,两次快照不一致,建议重查。"""


def _merge_ranges(start_block: int, classes: list[str]) -> list[dict]:
    """把逐块类别合并为连续区间 [start, end] 的清单。"""
    ranges: list[dict] = []
    if not classes:
        return ranges
    run_start = 0
    run_class = classes[0]
    for i in range(1, len(classes) + 1):
        if i == len(classes) or classes[i] != run_class:
            ranges.append(
                {
                    "class": run_class,
                    "start": start_block + run_start,
                    "end": start_block + i - 1,
                    "count": i - run_start,
                }
            )
            if i < len(classes):
                run_start = i
                run_class = classes[i]
    return ranges


# ---- FIEMAP 结构定义(与 <linux/fiemap.h> 二进制兼容)----
class _FiemapExtent(ctypes.Structure):
    # 4 个 u64 + fe_flags(u32) + fe_reserved[2](u32*2) = 44 字节,
    # 内核结构整体按 8 对齐共 56 字节,尾部补 3 个 u32 占位。
    _fields_ = [
        ("fe_logical", ctypes.c_uint64),
        ("fe_physical", ctypes.c_uint64),
        ("fe_length", ctypes.c_uint64),
        ("fe_reserved64", ctypes.c_uint64),
        ("fe_flags", ctypes.c_uint32),
        ("fe_reserved", ctypes.c_uint32 * 2),
        ("_tail_pad", ctypes.c_uint32 * 3),
    ]


class _Fiemap(ctypes.Structure):
    # fm_extents 是柔性数组,头部固定 32 字节(与内核 sizeof 一致)。
    _fields_ = [
        ("fm_start", ctypes.c_uint64),
        ("fm_length", ctypes.c_uint64),
        ("fm_flags", ctypes.c_uint32),
        ("fm_mapped_extents", ctypes.c_uint32),
        ("fm_extent_count", ctypes.c_uint32),
        ("fm_reserved", ctypes.c_uint32),
        ("fm_extents", _FiemapExtent * 0),
    ]


_FIEMAP_HEADER = 32
_FIEMAP_EXTENT_SIZE = ctypes.sizeof(_FiemapExtent)
assert _FIEMAP_EXTENT_SIZE == 56
# _IOWR('f', 11, struct fiemap):size 字段只取固定头部 32 字节
FS_IOC_FIEMAP = (3 << 30) | (_FIEMAP_HEADER << 16) | (ord("f") << 8) | 11


def _fiemap_extents(path: str, sync: bool = True) -> list[tuple[int, int, int]]:
    """返回 [(逻辑偏移, 长度, flags), ...];不支持时抛 OSError(errno)。

    单次 ioctl 最多返回 ``FIEMAP_MAX_EXTENTS`` 个 extent,碎块较多时
    依据上次返回的最后逻辑偏移续查,直到带上 LAST 标志的 extent 出现。

    ``sync=True`` 时带 FIEMAP_FLAG_SYNC 先回写脏页,用于正式核对;
    状态轮询等只读探测可传 ``False`` 避免每秒触发全文件回写。
    """
    size = os.path.getsize(path)
    extents: list[tuple[int, int, int]] = []
    start = 0
    fd = os.open(path, os.O_RDONLY)
    try:
        while True:
            buf_size = _FIEMAP_HEADER + _FIEMAP_EXTENT_SIZE * FIEMAP_MAX_EXTENTS
            buf = (ctypes.c_char * buf_size)()
            fm = _Fiemap.from_buffer(buf)
            fm.fm_start = start
            fm.fm_length = size - start
            # 正式核对先回写脏页再取映射,让分配信息与磁盘状态对齐
            fm.fm_flags = FIEMAP_FLAG_SYNC if sync else 0
            fm.fm_extent_count = FIEMAP_MAX_EXTENTS
            fcntl.ioctl(fd, FS_IOC_FIEMAP, buf)

            next_start = start
            saw_last = False
            for i in range(fm.fm_mapped_extents):
                ext = _FiemapExtent.from_buffer(
                    buf, _FIEMAP_HEADER + i * _FIEMAP_EXTENT_SIZE
                )
                extents.append((ext.fe_logical, ext.fe_length, ext.fe_flags))
                # 下一轮从本 extent 末尾之后开始,避免重复返回同一 extent
                next_start = max(next_start, ext.fe_logical + ext.fe_length)
                if ext.fe_flags & FIEMAP_EXTENT_LAST:
                    saw_last = True
            if saw_last or fm.fm_mapped_extents == 0 or next_start <= start:
                break
            start = next_start
            if start >= size:
                break
    finally:
        os.close(fd)
    return extents


def _seek_data_map(path: str, size: int) -> list[tuple[int, int]]:
    """用 SEEK_DATA/SEEK_HOLE 回退实现,返回已分配的 [(偏移, 长度), ...]。

    与 FIEMAP 不同,该接口区分不出 unwritten 预分配与已写区段,但两者都
    属于"占盘",对空洞/占盘的判定足够。不支持时抛 OSError。
    """
    allocated: list[tuple[int, int]] = []
    fd = os.open(path, os.O_RDONLY)
    try:
        offset = 0
        while offset < size:
            try:
                data_start = os.lseek(fd, offset, os.SEEK_DATA)
            except OSError as exc:
                # ENXIO:从 offset 到 EOF 全是洞
                if exc.errno == errno.ENXIO:
                    break
                raise
            hole_start = os.lseek(fd, data_start, os.SEEK_HOLE)
            allocated.append((data_start, hole_start - data_start))
            offset = hole_start
    finally:
        os.close(fd)
    return allocated

# 整理状态机
IDLE = "idle"
SCANNING = "scanning"
PAUSED = "paused"
RECLAIMING = "reclaiming"
DONE = "done"
CANCELED = "canceled"


class BlockError(Exception):
    """块号或长度非法。"""


class PunchHoleError(OSError):
    """打洞释放失败。"""


class ReclaimBusyError(Exception):
    """已有整理任务在运行。"""


def punch_hole(fd: int, offset: int, length: int) -> None:
    """对打开的文件描述符执行打洞,失败时抛出带 errno 的异常。"""
    rc = _libc.fallocate(
        fd,
        FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE,
        offset,
        length,
    )
    if rc != 0:
        err = ctypes.get_errno()
        raise PunchHoleError(err, os.strerror(err))


def preallocate(fd: int, offset: int, length: int) -> None:
    """普通 fallocate:预分配空间(占盘、读为零),不改变表观长度语义外的内容。"""
    rc = _libc.fallocate(fd, FALLOC_FL_ALLOCATE, offset, length)
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


@dataclass
class DiskImage:
    """单个 RAW 镜像的块级读写与空间统计。"""

    path: str
    block_size: int = BLOCK_SIZE

    def __post_init__(self) -> None:
        if not os.path.exists(self.path):
            raise FileNotFoundError(self.path)
        self.size = os.path.getsize(self.path)
        if self.size % self.block_size != 0:
            # 仅支持整块镜像,保证块号语义清晰
            raise ValueError(
                f"镜像长度 {self.size} 不是 {self.block_size} 的整数倍"
            )
        self.block_count = self.size // self.block_size

    # ---- 基本属性 ----
    def blocks_on_disk_bytes(self) -> int:
        """实际占用磁盘字节数(st_blocks * 512)。"""
        return os.stat(self.path).st_blocks * 512

    def is_zero_block(self, fd: int, block_no: int) -> bool:
        fd.seek(block_no * self.block_size)
        data = fd.read(self.block_size)
        if len(data) != self.block_size:
            raise BlockError(f"块 {block_no} 读取长度异常: {len(data)}")
        return not any(data)

    # ---- 分配信息 ----
    def allocation_map(self, sync: bool = True) -> tuple[list[bool], str]:
        """返回 (每块是否占盘的布尔表, 数据来源)。

        来源为 ``"fiemap"`` 或 ``"seek_hole"``;两者都不被底层文件系统
        支持时抛 :class:`AllocationUnsupportedError`,页面据此说明原因。
        预分配但尚未写入的空间(unwritten extent)同样标记为占盘。

        ``sync=True`` 时 FIEMAP 先回写脏页(正式核对用);状态轮询可传
        ``False`` 走轻量探测。

        注意:``"seek_hole"`` 是降级来源。Linux 的 SEEK_DATA 不报告
        unwritten 预分配区段,因此该来源下预分配未写入块可能被归为空洞;
        已写入(含写零)块与普通洞仍可正确区分。调用方应把 seek_hole
        视为降级结果并向值班员提示。
        """
        try:
            extents = _fiemap_extents(self.path, sync=sync)
            source = "fiemap"
        except OSError as exc:
            if exc.errno not in (errno.EOPNOTSUPP, errno.ENOTTY, errno.EINVAL):
                raise
            try:
                extents = [
                    (off, length, 0)
                    for off, length in _seek_data_map(self.path, self.size)
                ]
                source = "seek_hole"
            except OSError as exc2:
                # 语义上是"操作不被支持",固定用 EOPNOTSUPP,
                # 消息里同时保留两个接口各自的 errno
                raise AllocationUnsupportedError(
                    errno.EOPNOTSUPP,
                    "底层文件系统不支持 FIEMAP"
                    f"({errno.errorcode.get(exc.errno, exc.errno)}) 且 "
                    "SEEK_DATA/SEEK_HOLE 也不可用"
                    f"({errno.errorcode.get(exc2.errno, exc2.errno)}),"
                    "无法取得块分配信息",
                ) from exc2

        allocated = [False] * self.block_count
        for logical, length, _flags in extents:
            first = logical // self.block_size
            last = (logical + length - 1) // self.block_size
            for b in range(first, min(last, self.block_count - 1) + 1):
                allocated[b] = True
        return allocated, source

    def read_range(self, start_block: int, count: int) -> bytes:
        """一次性读回连续 count 个块,保证区间字节取自同一次读操作。"""
        self._check_block(start_block)
        self._check_block(start_block + count - 1)
        with open(self.path, "rb") as f:
            f.seek(start_block * self.block_size)
            data = f.read(count * self.block_size)
        if len(data) != count * self.block_size:
            raise BlockError(
                f"区间 [{start_block}, +{count}) 读取长度异常: {len(data)}"
            )
        return data

    def preallocate_blocks(self, start_block: int, count: int) -> None:
        """预分配 [start_block, start_block+count) 的磁盘空间。"""
        self._check_block(start_block)
        self._check_block(start_block + count - 1)
        fd = os.open(self.path, os.O_RDWR)
        try:
            preallocate(
                fd, start_block * self.block_size, count * self.block_size
            )
        finally:
            os.close(fd)

    # ---- 块读写 ----
    def read_block(self, block_no: int) -> bytes:
        self._check_block(block_no)
        with open(self.path, "rb") as f:
            f.seek(block_no * self.block_size)
            data = f.read(self.block_size)
        return data

    def write_block(self, block_no: int, data: bytes) -> None:
        """写入一个完整块(不足 4 KiB 视为非法)。"""
        self._check_block(block_no)
        if len(data) != self.block_size:
            raise BlockError(
                f"写入数据长度必须为 {self.block_size} 字节,收到 {len(data)}"
            )
        with open(self.path, "r+b") as f:
            f.seek(block_no * self.block_size)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())

    # ---- 打洞 ----
    def punch_block(self, fd, block_no: int) -> None:
        self._check_block(block_no)
        punch_hole(fd.fileno(), block_no * self.block_size, self.block_size)

    def _check_block(self, block_no: int) -> None:
        if not (0 <= block_no < self.block_count):
            raise BlockError(
                f"块号 {block_no} 越界,合法范围 0..{self.block_count - 1}"
            )


@dataclass
class ReclaimStatus:
    state: str = IDLE
    total_blocks: int = 0
    zero_blocks: list[int] = field(default_factory=list)
    pending: list[int] = field(default_factory=list)
    reclaimed: list[int] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)
    skipped: list[int] = field(default_factory=list)
    policy: str = "wait"
    message: str = ""


class ReclaimManager:
    """后台整理线程 + 每块锁 + 状态机。"""

    def __init__(self, image: DiskImage):
        self.image = image
        self.status = ReclaimStatus(total_blocks=image.block_count)
        self._thread: threading.Thread | None = None
        self._wake = threading.Event()      # 暂停 -> 继续的通知
        self._cancel = threading.Event()
        self._pause_requested = threading.Event()
        self._block_locks: dict[int, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # ---- 每块锁:整理与写入互斥 ----
    def _lock_for(self, block_no: int) -> threading.Lock:
        with self._locks_guard:
            lk = self._block_locks.get(block_no)
            if lk is None:
                lk = threading.Lock()
                self._block_locks[block_no] = lk
            return lk

    # ---- 生命周期 ----
    def is_running(self) -> bool:
        return self.status.state in (SCANNING, PAUSED, RECLAIMING)

    def start(self, policy: str = "wait") -> None:
        if policy not in ("wait", "skip"):
            raise BlockError("policy 只能是 wait 或 skip")
        if self.is_running():
            raise ReclaimBusyError("整理任务已在运行")
        self.status = ReclaimStatus(
            total_blocks=self.image.block_count, policy=policy
        )
        self._wake.clear()
        self._cancel.clear()
        self._pause_requested.clear()
        self._thread = threading.Thread(
            target=self._run, name="reclaim", daemon=True
        )
        self._thread.start()

    def pause(self) -> None:
        """在扫描完成后、释放前暂停(若正在扫描则等扫描结束再停)。

        释放阶段发出请求后,线程在当前块处理完的块边界停住,
        保证暂停期间其他块仍可正常读写。
        """
        if self.status.state not in (SCANNING, RECLAIMING):
            raise BlockError("当前状态不可暂停")
        self._pause_requested.set()
        self._wake.clear()

    def resume(self) -> None:
        if self.status.state != PAUSED:
            raise BlockError("仅暂停状态可继续")
        self._pause_requested.clear()
        self.status.state = RECLAIMING
        self._wake.set()

    def cancel(self) -> None:
        if not self.is_running():
            raise BlockError("没有运行中的整理任务")
        self._cancel.set()
        self._wake.set()

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    # ---- 后台线程主体 ----
    def _run(self) -> None:
        st = self.status
        try:
            st.state = SCANNING
            st.message = "正在扫描全零块"
            zeros: list[int] = []
            with open(self.image.path, "rb+") as fd:
                for b in range(self.image.block_count):
                    if self._cancel.is_set():
                        st.state = CANCELED
                        st.message = "已取消(扫描阶段)"
                        return
                    if self.image.is_zero_block(fd, b):
                        zeros.append(b)
            st.zero_blocks = zeros
            st.pending = list(zeros)

            # 要求的暂停点:扫描出零块后、释放前
            st.state = PAUSED
            st.message = f"扫描完成,发现 {len(zeros)} 个全零块,等待手动继续"
            self._wake.wait()
            if self._cancel.is_set():
                st.state = CANCELED
                st.message = "已取消(释放前)"
                return

            st.state = RECLAIMING
            st.message = "正在释放零块占用"
            with open(self.image.path, "r+b") as fd:
                while st.pending:
                    if self._cancel.is_set():
                        st.state = CANCELED
                        st.message = "已取消(释放阶段)"
                        return
                    if self._pause_requested.is_set():
                        # 块边界暂停,其他块仍可正常读写
                        st.state = PAUSED
                        st.message = "已暂停,可手动继续"
                        self._wake.wait()
                        if self._cancel.is_set():
                            st.state = CANCELED
                            st.message = "已取消(暂停后)"
                            return
                        st.state = RECLAIMING
                        st.message = "正在释放零块占用"

                    b = st.pending[0]
                    lock = self._lock_for(b)
                    with lock:
                        # 拿到锁后复核:可能在等待期间被写入而不再是零块,
                        # 或已被 skip 策略的写入标记跳过。
                        if b in st.skipped:
                            st.pending.pop(0)
                            continue
                        try:
                            if not self.image.is_zero_block(fd, b):
                                # 块已被改写,不再释放,也不算失败
                                if b not in st.skipped:
                                    st.skipped.append(b)
                                st.pending.pop(0)
                                continue
                            self.image.punch_block(fd, b)
                            fd.flush()
                            os.fsync(fd.fileno())
                            st.reclaimed.append(b)
                            st.pending.pop(0)
                        except OSError as exc:
                            st.failed.append(
                                {
                                    "block": b,
                                    "error": f"[{errno.errorcode.get(exc.errno, exc.errno)}] {exc.strerror or exc}",
                                }
                            )
                            st.pending.pop(0)
            if self._cancel.is_set():
                st.state = CANCELED
                st.message = "已取消"
            else:
                # 每个零块在出队时已明确归入:已释放 / 失败 / 跳过,
                # 失败块不得混入跳过列表。
                st.state = DONE
                st.message = (
                    f"完成:释放 {len(st.reclaimed)} 块,"
                    f"跳过 {len(st.skipped)} 块,失败 {len(st.failed)} 块"
                )
        except Exception as exc:  # 线程内兜底,状态仍可读
            st.state = "error"
            st.message = f"整理线程异常: {exc!r}"

    # ---- 写入冲突处理 ----
    def write_block(self, block_no: int, data: bytes, policy: str) -> dict:
        """写块;返回 {'written': bool, 'block': n, 'skipped': bool}。

        wait: 若该块正在整理,阻塞等整理完再写。
        skip: 若该块正在整理且拿不到块锁,本次跳过写入并登记跳过块号。
        """
        self.image._check_block(block_no)
        if len(data) != self.image.block_size:
            raise BlockError(
                f"写入数据长度必须为 {self.image.block_size} 字节"
            )
        lock = self._lock_for(block_no)
        st = self.status

        if policy == "skip":
            acquired = lock.acquire(blocking=False)
            if not acquired:
                if block_no not in st.skipped:
                    st.skipped.append(block_no)
                return {"block": block_no, "written": False, "skipped": True}
            try:
                self.image.write_block(block_no, data)
                # 若该块本在待释放队列,改写后整理线程复核时会自行跳过
                if block_no in st.zero_blocks and block_no not in st.skipped:
                    st.skipped.append(block_no)
                return {"block": block_no, "written": True, "skipped": False}
            finally:
                lock.release()

        # wait:与整理互斥,写完再放行
        with lock:
            self.image.write_block(block_no, data)
            if block_no in st.zero_blocks and block_no not in st.skipped:
                st.skipped.append(block_no)
        return {"block": block_no, "written": True, "skipped": False}

    # ---- 区间核对 ----
    def audit_range(
        self, start_block: int, count: int, attempts: int = 3
    ) -> dict:
        """核对连续区间内每个块的分配与读回内容,输出按类合并的连续区间。

        三类:
          * ``hole``        :读回全零且不占盘(稀疏洞);
          * ``zero_allocated``:读回全零且占盘(含预分配未写入);
          * ``nonzero``     :占盘且内容非零。

        一致性:整个核对期间持有范围内全部块锁,网页写块与后台打洞都会
        在块锁上排队,因此返回的分配表与读回字节对应同一时点;范围外的
        读写不受影响。即便如此仍做两次快照比对(防御文件被其他进程
        改动),不一致则重试,持续变化时抛 :class:`RangeChangedError`。
        """
        if count <= 0 or count > MAX_AUDIT_BLOCKS:
            raise BlockError(
                f"一次核对块数须在 1..{MAX_AUDIT_BLOCKS} 之间,收到 {count}"
            )
        self.image._check_block(start_block)
        self.image._check_block(start_block + count - 1)

        locks = [
            self._lock_for(start_block + i) for i in range(count)
        ]
        for lk in locks:  # 固定升序获取,避免与写块路径形成环
            lk.acquire()
        try:
            last_error: Exception | None = None
            for _ in range(attempts):
                try:
                    return self._audit_locked(start_block, count)
                except RangeChangedError as exc:
                    last_error = exc
            raise RangeChangedError(
                f"区间 [{start_block}, +{count}) 持续变化,多次核对仍不一致,"
                "请稍后重查"
            ) from last_error
        finally:
            for lk in reversed(locks):
                lk.release()

    def _audit_locked(self, start_block: int, count: int) -> dict:
        allocated, source = self.image.allocation_map()
        data = self.image.read_range(start_block, count)
        # 第二次取分配信息并复读字节,确认两次之间区间未被改写
        allocated2, source2 = self.image.allocation_map()
        data2 = self.image.read_range(start_block, count)

        end = start_block + count
        if allocated[start_block:end] != allocated2[start_block:end]:
            raise RangeChangedError("分配信息在核对期间发生变化")
        if data != data2:
            raise RangeChangedError("块内容在核对期间发生变化")

        classes: list[str] = []
        for i in range(count):
            b = start_block + i
            chunk = data[i * self.image.block_size:(i + 1) * self.image.block_size]
            if not any(chunk):
                classes.append(
                    "zero_allocated" if allocated[b] else "hole"
                )
            else:
                # 非零内容必然占盘;若与分配表矛盾说明快照已过期
                if not allocated[b]:
                    raise RangeChangedError(
                        f"块 {b} 读为非零但分配表显示为空洞"
                    )
                classes.append("nonzero")

        ranges = _merge_ranges(start_block, classes)
        summary = {"hole": 0, "zero_allocated": 0, "nonzero": 0}
        for item in ranges:
            summary[item["class"]] += item["count"]

        return {
            "start_block": start_block,
            "count": count,
            "block_size": self.image.block_size,
            "allocation_source": source if source == source2 else f"{source},{source2}",
            "degraded": source != "fiemap" or source2 != "fiemap",
            "consistent": True,
            "attempts_note": "两次快照一致",
            "summary": summary,
            "ranges": ranges,
            "blocks": [
                {
                    "block": start_block + i,
                    "class": classes[i],
                    "allocated": allocated[start_block + i],
                    "all_zero": classes[i] != "nonzero",
                }
                for i in range(count)
            ],
        }

    def snapshot(self) -> dict:
        st = self.status
        return {
            "state": st.state,
            "message": st.message,
            "policy": st.policy,
            "total_blocks": st.total_blocks,
            "zero_block_count": len(st.zero_blocks),
            "zero_blocks": list(st.zero_blocks),
            "pending_count": len(st.pending),
            "reclaimed_count": len(st.reclaimed),
            "reclaimed_blocks": list(st.reclaimed),
            "failed": list(st.failed),
            "skipped_blocks": list(st.skipped),
            "skipped_count": len(st.skipped),
        }

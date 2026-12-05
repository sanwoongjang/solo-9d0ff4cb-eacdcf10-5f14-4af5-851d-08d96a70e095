"""块级镜像整理的核心逻辑。

与 Web 框架解耦,便于单元测试。针对 RAW 镜像以 4 KiB 为单位:
  * 扫描全零块;
  * 通过 fallocate(FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE) 在原文件
    原地释放零块占用,镜像表观长度和未改写字节保持不变;
  * 整理可在扫描完成后、释放前暂停,并支持手动继续 / 取消;
  * 写入某块时若该块正在整理,可等待(wait)或跳过(skip)。
"""

from __future__ import annotations

import ctypes
import errno
import os
import threading
from dataclasses import dataclass, field

BLOCK_SIZE = 4096

# <linux/falloc.h>
FALLOC_FL_KEEP_SIZE = 0x01
FALLOC_FL_PUNCH_HOLE = 0x02

_libc = ctypes.CDLL("libc.so.6", use_errno=True)
_libc.fallocate.argtypes = [
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_longlong,
    ctypes.c_longlong,
]
_libc.fallocate.restype = ctypes.c_int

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

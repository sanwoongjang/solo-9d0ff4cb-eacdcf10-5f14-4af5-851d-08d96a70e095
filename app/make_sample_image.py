"""生成样例 RAW 测试盘(带空白块)。

布局(默认 256 个 4 KiB 块 = 1 MiB):
  * 块 0..9   :写有标记数据(占用);
  * 块 10..127:全零块,但通过普通 write 落盘,实际占着磁盘(稀疏前);
  * 块 128..255:写有非零模式(占用)。
这样整理前实际占用 ≈ 表观长度,整理打洞后占用显著下降,而表观长度不变。

可选 --prealloc-start/--prealloc-len:用 fallocate(0) 预分配一段空间,
占盘但读回全零、从未写入,供区间核对区分"预分配零块"与"稀疏洞"。
"""

from __future__ import annotations

import argparse
import os

BLOCK = 4096

# 与 core.py 保持一致的 fallocate 普通模式(仅本脚本独立使用,避免导入依赖)
FALLOC_FL_ALLOCATE = 0x00


def make_image(
    path: str,
    blocks: int,
    zero_start: int,
    zero_end: int,
    prealloc_start: int | None = None,
    prealloc_len: int = 0,
) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    prealloc_set = set()
    if prealloc_start is not None and prealloc_len > 0:
        prealloc_set = set(range(prealloc_start, prealloc_start + prealloc_len))

    with open(path, "wb") as f:
        # 先定表观长度,未写位置天然是稀疏洞
        f.truncate(blocks * BLOCK)
        for b in range(blocks):
            if b in prealloc_set:
                continue  # 预分配段保持未写入,稍后由 fallocate 占盘
            if zero_start <= b < zero_end:
                f.seek(b * BLOCK)
                f.write(b"\x00" * BLOCK)          # 真实写入零,占用磁盘
            else:
                f.seek(b * BLOCK)
                f.write(bytes([(b % 255) + 1]) * BLOCK)  # 非零模式块(1..255)
        f.flush()
        os.fsync(f.fileno())

        if prealloc_set:
            import ctypes

            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            libc.fallocate.argtypes = [
                ctypes.c_int, ctypes.c_int,
                ctypes.c_longlong, ctypes.c_longlong,
            ]
            rc = libc.fallocate(
                f.fileno(),
                FALLOC_FL_ALLOCATE,
                prealloc_start * BLOCK,
                prealloc_len * BLOCK,
            )
            if rc != 0:
                err = ctypes.get_errno()
                raise OSError(err, f"预分配失败: {os.strerror(err)}")
            f.flush()
            os.fsync(f.fileno())

    st = os.stat(path)
    note = ""
    if prealloc_start is not None and prealloc_len > 0:
        note = (
            f",预分配占盘零块 {prealloc_start}.."
            f"{prealloc_start + prealloc_len - 1}"
        )
    print(
        f"已生成 {path}: 表观 {st.st_size} 字节,"
        f"实际占用 {st.st_blocks * 512} 字节,全零块 {zero_start}..{zero_end - 1}"
        f"{note}"
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--path", default="/data/disk.img")
    ap.add_argument("--blocks", type=int, default=256)
    ap.add_argument("--zero-start", type=int, default=10)
    ap.add_argument("--zero-end", type=int, default=128)
    ap.add_argument("--prealloc-start", type=int, default=None,
                    help="预分配起始块号(占盘、读零、未写入)")
    ap.add_argument("--prealloc-len", type=int, default=0,
                    help="预分配块数")
    args = ap.parse_args()
    make_image(
        args.path,
        args.blocks,
        args.zero_start,
        args.zero_end,
        args.prealloc_start,
        args.prealloc_len,
    )

"""生成样例 RAW 测试盘(带空白块)。

布局(默认 256 个 4 KiB 块 = 1 MiB):
  * 块 0..9   :写有标记数据(占用);
  * 块 10..127:全零块,但通过普通 write 落盘,实际占着磁盘(稀疏前);
  * 块 128..255:写有非零模式(占用)。
这样整理前实际占用 ≈ 表观长度,整理打洞后占用显著下降,而表观长度不变。
"""

from __future__ import annotations

import argparse
import os

BLOCK = 4096


def make_image(path: str, blocks: int, zero_start: int, zero_end: int) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "wb") as f:
        for b in range(blocks):
            if zero_start <= b < zero_end:
                f.write(b"\x00" * BLOCK)          # 真实写入零,占用磁盘
            else:
                f.write(bytes([(b % 255) + 1]) * BLOCK)  # 非零模式块(1..255)
        f.flush()
        os.fsync(f.fileno())
    st = os.stat(path)
    print(
        f"已生成 {path}: 表观 {st.st_size} 字节,"
        f"实际占用 {st.st_blocks * 512} 字节,全零块 {zero_start}..{zero_end - 1}"
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--path", default="/data/disk.img")
    ap.add_argument("--blocks", type=int, default=256)
    ap.add_argument("--zero-start", type=int, default=10)
    ap.add_argument("--zero-end", type=int, default=128)
    args = ap.parse_args()
    make_image(args.path, args.blocks, args.zero_start, args.zero_end)

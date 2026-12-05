"""端到端 HTTP 核对脚本(对运行中的服务执行)。

用法:
  BASE=http://127.0.0.1:8000 python3 -I tests/e2e_http_check.py

覆盖:块读写与回读、扫描后释放前暂停、暂停期间其他块可读写、
继续释放后实际占用下降且表观长度不变、未改写字节不变、skip 策略接口。
"""

import json
import os
import sys
import time
import urllib.request

BASE = os.environ.get("BASE", "http://127.0.0.1:8000")
BLOCK = 4096


def call(method, path, body=None):
    req = urllib.request.Request(BASE + path, method=method, data=body)
    try:
        with urllib.request.urlopen(req) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw and r.headers.get_content_type() == "application/json" else raw)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def wait_state(want, timeout=15):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        _, last = call("GET", "/api/status")
        if last["state"] == want:
            return last
        time.sleep(0.1)
    raise SystemExit(f"等不到状态 {want},最后状态 {last}")


def main():
    ok = []

    # 1. 初始状态
    _, s0 = call("GET", "/api/status")
    print(f"[初始] 表观={s0['image_size']} 占用={s0['allocated_bytes']} 块数={s0['total_blocks']}")
    assert s0["image_size"] == s0["allocated_bytes"], "样例盘整理前应完全占盘"
    size_before = s0["image_size"]
    alloc_before = s0["allocated_bytes"]

    # 2. 读块:零块与非零块
    _, z = call("GET", "/api/blocks/10")
    _, nz = call("GET", "/api/blocks/0")
    assert z["all_zero"] and not nz["all_zero"]
    st, raw = call("GET", "/api/blocks/0?raw=1")
    assert st == 200 and len(raw) == BLOCK
    ok.append("块读取(JSON/raw/零块判定)")

    # 3. 写块并回读
    payload = bytes([0x5A]) * BLOCK
    st, w = call("PUT", "/api/blocks/5?policy=wait", payload)
    assert st == 200 and w["written"] and w["readback_ok"], w
    _, back = call("GET", "/api/blocks/5?raw=1")
    assert back == payload, "写入数据读不回来"
    ok.append("写入后回读一致")

    # 4. 启动整理,必须在释放前暂停
    st, _ = call("POST", "/api/reclaim/start?policy=wait")
    assert st == 200
    paused = wait_state("paused")
    print(f"[暂停] 发现零块 {paused['zero_block_count']} 个,等待手动继续")
    _, sp = call("GET", "/api/status")
    assert sp["allocated_bytes"] == alloc_before, "暂停点不应已释放空间"
    ok.append("扫描后释放前暂停,且暂停时尚未释放")

    # 5. 暂停期间其他块照常读写
    other = bytes([0xC3]) * BLOCK
    st, w2 = call("PUT", "/api/blocks/2?policy=wait", other)
    assert w2["readback_ok"]
    _, back2 = call("GET", "/api/blocks/2?raw=1")
    assert back2 == other
    ok.append("暂停期间其他块照常读写")

    # 6. 手动继续,等完成
    st, _ = call("POST", "/api/reclaim/resume")
    assert st == 200
    done = wait_state("done")
    print(f"[完成] {done['message']} 失败块={done['failed']}")
    assert done["failed"] == [], f"存在释放失败块: {done['failed']}"

    # 7. 表观长度不变,实际占用下降
    _, s1 = call("GET", "/api/status")
    assert s1["image_size"] == size_before, "镜像表观长度被改变"
    saved = alloc_before - s1["allocated_bytes"]
    print(f"[回收] 占用 {alloc_before} -> {s1['allocated_bytes']},省出 {saved} 字节")
    assert saved == done["reclaimed_count"] * BLOCK
    ok.append("打洞回收且表观长度不变")

    # 8. 未改写字节保持原样(样例盘标记块内容为 (块号%255)+1 重复)
    _, b0 = call("GET", "/api/blocks/0?raw=1")
    _, b200 = call("GET", "/api/blocks/200?raw=1")
    assert b0 == bytes([1]) * BLOCK, b0[:4]
    assert b200 == bytes([(200 % 255) + 1]) * BLOCK
    # 被释放的零块读回仍为零(洞)
    _, b10 = call("GET", "/api/blocks/10?raw=1")
    assert b10 == b"\x00" * BLOCK
    ok.append("未改写字节不变,零块位置读回仍为零")

    # 9. skip 策略接口:无冲突时正常写入;任务进行中冲突跳过由单测覆盖
    st, w3 = call("PUT", "/api/blocks/7?policy=skip", bytes([0x77]) * BLOCK)
    assert st == 200 and w3["written"] and not w3["skipped"]
    _, b7 = call("GET", "/api/blocks/7?raw=1")
    assert b7 == bytes([0x77]) * BLOCK
    ok.append("skip 策略写入与回读")

    # 10. 越界与非法长度
    st, _ = call("GET", "/api/blocks/99999")
    assert st == 404
    st, _ = call("PUT", "/api/blocks/5?policy=wait", b"short")
    assert st == 400
    ok.append("非法块号/长度被拒")

    print("\n全部通过:")
    for item in ok:
        print("  -", item)


if __name__ == "__main__":
    main()

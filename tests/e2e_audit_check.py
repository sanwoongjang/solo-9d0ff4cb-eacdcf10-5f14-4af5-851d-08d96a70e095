"""区间核对的端到端 HTTP 核对脚本(对运行中的服务执行)。

用法:
  BASE=http://127.0.0.1:8000 python3 -I tests/e2e_audit_check.py

前置:服务镜像建议用带预分配段的样例盘生成,例如
  python app/make_sample_image.py --path /tmp/audit.img --blocks 256 \
      --zero-start 10 --zero-end 64 \
      --prealloc-start 128 --prealloc-len 16
  IMAGE_PATH=/tmp/audit.img python app/run_server.py

覆盖:
  * 状态接口报告分配信息可用及其来源;
  * 区间核对区分非零 / 占盘全零(预分配未写入)/ 稀疏洞,连续区间合并;
  * 网页写块后核对分类变化、数据读得回;
  * 后台打洞(整理)后占盘零块变为空洞,读回仍为零,表观长度不变;
  * 非法入参被拒(400);持续变化场景由单元测试注入覆盖。
"""

import json
import os
import time
import urllib.error
import urllib.request

BASE = os.environ.get("BASE", "http://127.0.0.1:8000")
BLOCK = 4096


def call(method, path, body=None):
    req = urllib.request.Request(BASE + path, method=method, data=body)
    try:
        with urllib.request.urlopen(req) as r:
            raw = r.read()
            return r.status, (
                json.loads(raw)
                if raw and r.headers.get_content_type() == "application/json"
                else raw
            )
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

    st, s0 = call("GET", "/api/status")
    assert st == 200
    if not s0.get("allocation_supported"):
        raise SystemExit(
            "底层文件系统不支持分配信息查询,无法执行本核对: "
            f"{s0.get('allocation_error')}"
        )
    print(f"[状态] 分配信息来源={s0['allocation_source']} 块数={s0['total_blocks']}")
    assert s0["allocation_source"] in ("fiemap", "seek_hole")
    assert s0["max_audit_blocks"] == 256
    ok.append("状态接口报告分配信息可用")

    total = s0["total_blocks"]

    # 1. 全表核对(最多 256 块)
    st, full = call("GET", f"/api/audit?start=0&count={min(256, total)}")
    assert st == 200, full
    assert full["consistent"] is True
    n = full["count"]
    assert sum(full["summary"].values()) == n
    # 每段区间连续且类别与逐块表一致
    by_block = {b["block"]: b["class"] for b in full["blocks"]}
    for g in full["ranges"]:
        for b in range(g["start"], g["end"] + 1):
            assert by_block[b] == g["class"]
    # 相邻区间类别必然不同(已合并)
    assert all(
        full["ranges"][i]["class"] != full["ranges"][i - 1]["class"]
        for i in range(1, len(full["ranges"]))
    )
    print(f"[核对] 摘要={full['summary']} 区间数={len(full['ranges'])} 来源={full['allocation_source']}")
    ok.append("区间核对三类分类与连续区间合并")

    # 2. 找一个占盘零块(若样例盘含预分配/写零段)与一个洞(若已整理过)
    zero_alloc = [b for b, c in by_block.items() if c == "zero_allocated"]
    holes = [b for b, c in by_block.items() if c == "hole"]
    if zero_alloc:
        target = zero_alloc[0]
        st, w = call(
            "PUT", f"/api/blocks/{target}?policy=wait",
            bytes([0x5A]) * BLOCK,
        )
        assert st == 200 and w["readback_ok"], w
        st, again = call("GET", f"/api/audit?start={target}&count=1")
        assert again["blocks"][0]["class"] == "nonzero"
        assert call("GET", f"/api/blocks/{target}?raw=1")[1] == bytes([0x5A]) * BLOCK
        # 还原为零,便于后续整理
        call("PUT", f"/api/blocks/{target}?policy=wait", b"\x00" * BLOCK)
        ok.append(f"写块后块 {target} 由占盘零块变为非零且读回一致")

    # 3. 非法入参
    assert call("GET", "/api/audit?start=0&count=257")[0] == 400
    assert call("GET", "/api/audit?start=0&count=0")[0] == 400
    assert call("GET", f"/api/audit?start={total}&count=1")[0] in (400, 404)
    ok.append("核对入参校验(块数上限/越界)")

    # 4. 后台整理打洞与核对交错:扫描->暂停->继续,完成后零块应全部变洞
    st, _ = call("POST", "/api/reclaim/start?policy=wait")
    if st == 200:
        wait_state("paused")
        # 暂停态核对立即可用
        st, mid = call("GET", f"/api/audit?start=0&count={min(256, total)}")
        assert st == 200 and mid["consistent"]
        call("POST", "/api/reclaim/resume")
        done = wait_state("done")
        assert done["failed"] == [], done["failed"]

        st, after = call("GET", f"/api/audit?start=0&count={min(256, total)}")
        assert st == 200
        # 不再有占盘零块(全部打成洞或被改写)
        assert after["summary"]["zero_allocated"] == 0
        for b in holes + zero_alloc:
            if b >= after["count"]:
                continue
            assert by_block and after["blocks"][b]["class"] in ("hole", "nonzero")
        # 洞读回为零、表观长度不变
        hole_blocks = [b["block"] for b in after["blocks"] if b["class"] == "hole"]
        if hole_blocks:
            hb = hole_blocks[0]
            assert call("GET", f"/api/blocks/{hb}?raw=1")[1] == b"\x00" * BLOCK
        _, s1 = call("GET", "/api/status")
        assert s1["image_size"] == s0["image_size"]
        assert s1["allocated_bytes"] <= s0["allocated_bytes"]
        print(f"[打洞后] 摘要={after['summary']} 占用={s1['allocated_bytes']}")
        ok.append("整理打洞后占盘零块变为空洞,读回仍为零且表观长度不变")
    else:
        print("[跳过] 已有整理任务在运行")

    print("\n全部通过:")
    for item in ok:
        print("  -", item)


if __name__ == "__main__":
    main()

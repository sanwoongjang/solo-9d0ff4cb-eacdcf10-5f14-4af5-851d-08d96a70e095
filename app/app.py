"""RAW 镜像在线整理 Web 服务(Flask)。

提供:
  GET  /                  整理控制台页面
  GET  /api/status        镜像与整理状态(含实际占用字节、跳过块)
  GET  /api/blocks/<n>    读一个 4 KiB 块
  PUT  /api/blocks/<n>    写一个 4 KiB 块(?policy=wait|skip)
  GET  /api/audit         区间核对:空洞 / 占盘全零(含预分配)/ 非零连续区间
  POST /api/reclaim/start ?policy=wait|skip   扫描并在释放前暂停
  POST /api/reclaim/pause                    块边界暂停
  POST /api/reclaim/resume                   手动继续
  POST /api/reclaim/cancel                   取消
"""

from __future__ import annotations

import os

from flask import Flask, jsonify, render_template, request

from core import (
    BLOCK_SIZE,
    MAX_AUDIT_BLOCKS,
    AllocationUnsupportedError,
    BlockError,
    DiskImage,
    RangeChangedError,
    ReclaimBusyError,
    ReclaimManager,
)

IMAGE_PATH = os.environ.get("IMAGE_PATH", "/data/disk.img")

app = Flask(__name__)
image = DiskImage(IMAGE_PATH)
manager = ReclaimManager(image)


def _error(exc: Exception, status: int = 400):
    return jsonify({"error": str(exc)}), status


@app.get("/")
def index():
    return render_template(
        "index.html",
        image_path=image.path,
        block_size=BLOCK_SIZE,
    )


@app.get("/api/status")
def status():
    st = manager.snapshot()
    st.update(
        {
            "image_path": image.path,
            "image_size": image.size,
            "allocated_bytes": image.blocks_on_disk_bytes(),
            "block_size": BLOCK_SIZE,
            "max_audit_blocks": MAX_AUDIT_BLOCKS,
        }
    )
    try:
        # 轮询只读探测,不强制回写脏页;正式核对仍走 sync=True
        _, source = image.allocation_map(sync=False)
        st.update(
            {
                "allocation_supported": True,
                "allocation_source": source,
                "allocation_degraded": source != "fiemap",
                "allocation_error": None,
            }
        )
    except AllocationUnsupportedError as exc:
        st.update(
            {
                "allocation_supported": False,
                "allocation_source": None,
                "allocation_degraded": False,
                "allocation_error": str(exc),
            }
        )
    return jsonify(st)


@app.get("/api/blocks/<int:block_no>")
def read_block(block_no: int):
    try:
        data = image.read_block(block_no)
    except BlockError as exc:
        return _error(exc, 404)
    # 返回十六进制预览 + 全零标记,完整二进制可用 ?raw=1 取
    if request.args.get("raw") == "1":
        return data, 200, {"Content-Type": "application/octet-stream"}
    preview = data[:32].hex()
    return jsonify(
        {
            "block": block_no,
            "size": len(data),
            "all_zero": not any(data),
            "hex_preview": preview,
            "hex_full": data.hex(),
        }
    )


@app.put("/api/blocks/<int:block_no>")
def write_block(block_no: int):
    policy = request.args.get("policy", "wait")
    if policy not in ("wait", "skip"):
        return _error(BlockError("policy 只能是 wait 或 skip"))
    data = request.get_data()
    if len(data) != BLOCK_SIZE:
        return _error(
            BlockError(
                f"请求体必须恰好为 {BLOCK_SIZE} 字节,收到 {len(data)} 字节"
            )
        )
    try:
        result = manager.write_block(block_no, data, policy)
    except BlockError as exc:
        return _error(exc, 404)
    # 写入成功的数据须读得回来:立刻回读校验
    if result["written"]:
        back = image.read_block(block_no)
        result["readback_ok"] = back == data
        if not result["readback_ok"]:
            return jsonify(result), 500
    return jsonify(result)


@app.get("/api/audit")
def audit():
    """区间核对:?start=<起始块>&count=<块数,最多 256>。

    分配信息与读回字节在同一次持锁快照内取得;区间持续变化返回 409
    提示重查;底层文件系统无法提供分配信息时返回 501 并说明原因。
    """
    try:
        start = int(request.args.get("start", "0"))
        count = int(request.args.get("count", str(MAX_AUDIT_BLOCKS)))
    except (TypeError, ValueError):
        return _error(BlockError("start 与 count 必须是整数"))
    try:
        result = manager.audit_range(start, count)
    except RangeChangedError as exc:
        return _error(exc, 409)
    except AllocationUnsupportedError as exc:
        return (
            jsonify(
                {
                    "error": str(exc),
                    "allocation_supported": False,
                    "reason": f"[{errno_name(exc.errno)}] {exc.strerror or exc}",
                }
            ),
            501,
        )
    except BlockError as exc:
        return _error(exc, 400)
    return jsonify(result)


def errno_name(code: int | None) -> str:
    import errno as _errno

    if code is None:
        return "UNKNOWN"
    return _errno.errorcode.get(code, str(code))


@app.post("/api/reclaim/start")
def reclaim_start():
    policy = request.args.get("policy", "wait")
    try:
        manager.start(policy=policy)
    except (BlockError, ReclaimBusyError) as exc:
        return _error(exc, 409)
    return jsonify(manager.snapshot())


@app.post("/api/reclaim/pause")
def reclaim_pause():
    try:
        manager.pause()
    except BlockError as exc:
        return _error(exc, 409)
    return jsonify(manager.snapshot())


@app.post("/api/reclaim/resume")
def reclaim_resume():
    try:
        manager.resume()
    except BlockError as exc:
        return _error(exc, 409)
    return jsonify(manager.snapshot())


@app.post("/api/reclaim/cancel")
def reclaim_cancel():
    try:
        manager.cancel()
    except BlockError as exc:
        return _error(exc, 409)
    manager.join(timeout=5)
    return jsonify(manager.snapshot())


if __name__ == "__main__":
    # 本机直接运行时的开发服务器;容器内用 waitress
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))

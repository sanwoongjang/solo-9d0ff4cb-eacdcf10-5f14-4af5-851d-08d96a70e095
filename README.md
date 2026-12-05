# RAW 镜像在线整理台

针对样例 RAW 测试盘里**占着磁盘的全零块**,提供 Flask 网页:按 4 KiB 块读写镜像,
并通过 `fallocate(FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE)` 在**原文件**上把全零块
打成稀疏洞,回收实际占用;镜像表观长度与未改写的字节保持原样。

## 功能对照(需求 → 实现)

| 需求 | 实现 |
| --- | --- |
| 按 4 KiB 块读写镜像 | `GET/PUT /api/blocks/<块号>`,写入必须恰好 4096 字节 |
| 原文件释放全零块占用 | ctypes 调 libc `fallocate` 打洞,不复制、不重建文件 |
| 镜像长度和未改写字节不变 | `KEEP_SIZE` 保证长度;洞位置读回仍为零;有测试断言非零块字节不变 |
| 扫描后、释放前可暂停,手动继续 | 状态机 `scanning → paused(强制暂停点)→ reclaiming → done`,网页按钮继续 |
| 暂停时其他块照常读写 | 暂停只在块边界生效,不持任何块锁;普通块读写不受影响 |
| 写入遇上同块整理:等待或跳过 | `?policy=wait`(块锁阻塞到整理完)/ `?policy=skip`(拿不到锁立即跳过并登记块号) |
| 写入成功的数据须读得回 | 每次成功写入后服务端立即回读比对,返回 `readback_ok` |
| 显示实际占用字节数与跳过块 | 页面展示 `st_blocks*512` 实际占用、跳过块号清单;`/api/status` 同字段 |
| 释放失败标出块号,镜像仍可读写 | 失败逐块捕获,页面红色表格列出块号与 errno;线程继续其余块,镜像读写不受影响 |
| Docker Compose 启动 | `docker compose up --build`,卷 `disk_data` 持久化镜像 |

## 目录结构

```
app/
  core.py                 # 核心:DiskImage(块IO/打洞)、ReclaimManager(状态机/块锁/冲突策略)
  app.py                  # Flask 路由与回读校验
  run_server.py           # waitress 启动器
  make_sample_image.py    # 样例盘生成器(零块是真实写入、占盘的)
  templates/index.html    # 控制台页面(1 秒轮询状态)
  requirements.txt
  Dockerfile
tests/
  test_core.py            # 核心逻辑 7 项
  test_web.py             # Flask 层 5 项
  test_conflict_http.py   # HTTP 下 wait/skip 冲突、失败标记 3 项
  e2e_http_check.py       # 对运行中服务的端到端核对
docker-compose.yml
```

## Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 首次启动自动在卷 `disk_data` 内生成 1 MiB 样例盘(256 块,块 10..127 为占盘零块);
  容器重启**不会**覆盖已有镜像。
- 要整理自己的镜像,把 compose 的卷映射改成宿主文件,例如:
  `volumes: ["/srv/vm/disk.raw:/data/disk.img"]`(宿主文件系统需支持打洞,ext4/xfs 均可)。
- 注意:网络/overlay 文件系统(如某些挂载)可能不支持 `fallocate` 打洞,此时页面会
  在失败表格中标出块号与 errno,镜像仍可正常读写。

## 本机直接运行(无 Docker 时)

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r app/requirements.txt
python app/make_sample_image.py --path /tmp/disk.img
IMAGE_PATH=/tmp/disk.img python -m waitress --listen=127.0.0.1:8000 app:app   # 在 app/ 目录下
```

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/status` | 状态、实际占用 `allocated_bytes`、跳过块、失败块 |
| GET | `/api/blocks/<n>` | 读块 JSON(含 `all_zero`、完整 `hex_full`);`?raw=1` 取二进制 |
| PUT | `/api/blocks/<n>?policy=wait\|skip` | 写 4096 字节,返回 `written/skipped/readback_ok` |
| POST | `/api/reclaim/start?policy=wait\|skip` | 扫描并在释放前暂停 |
| POST | `/api/reclaim/pause` `/resume` `/cancel` | 暂停(块边界)/继续/取消 |

## 测试

```bash
python -I tests/test_core.py
python -I tests/test_web.py            # 需 Flask,可用 TEST_DEPS 指定依赖目录
python -I tests/test_conflict_http.py
BASE=http://127.0.0.1:8000 python -I tests/e2e_http_check.py
```

## 已知限制(余项)

- 仅服务单个镜像(`IMAGE_PATH`),多镜像需多实例;镜像长度须为 4096 的整数倍。
- 打洞要求底层文件系统支持 `fallocate`;不支持时按失败块处理,不做自动回退复制。
- 页面块编辑器使用整块十六进制文本(8192 字符),面向值班核对场景,未做二进制上传表单。
- 无鉴权,默认绑定部署在内网;对外暴露需自行加认证。

# RAW 镜像在线整理台

针对样例 RAW 测试盘里**占着磁盘的全零块**,提供 Flask 网页:按 4 KiB 块读写镜像,
并通过 `fallocate(FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE)` 在**原文件**上把全零块
打成稀疏洞,回收实际占用;镜像表观长度与未改写的字节保持原样。

同时提供**区间核对**:同样读回全零的块,进一步区分稀疏洞(不占盘)、占盘全零块
(含预分配但尚未写入的 unwritten 空间)与非零块,按连续区间列出,供值班员填起始块号
和块数核对,一次最多 256 块。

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
| 区分空洞 / 占盘全零(含预分配)/ 非零 | FIEMAP 取每块分配信息,与同次读回字节一起分三类,按连续区间合并输出 |
| 一次核对最多 256 块,填起始块号与块数 | `GET /api/audit?start=&count=`,超限/越界返回 400 |
| 分配情况与读回字节对应同一时点 | 核对持有范围内全部块锁,网页写块/后台打洞在锁上排队;并做两次快照比对,不一致自动重试 |
| 范围外仍可读写 | 核对只锁所选范围的块,范围外块锁不获取,读写不被阻塞(有并发实测) |
| 范围持续变化可提示重查 | 多次快照仍不一致时返回 409 `RangeChangedError`,页面提示稍后重查 |
| 文件系统无法提供分配信息时说明原因 | FIEMAP 失败回退 SEEK_DATA/SEEK_HOLE(降级);都不可用时 `/api/audit` 返回 501,页面黄条说明 |
| Docker Compose 启动 | `docker compose up --build`,卷 `disk_data` 持久化镜像 |

## 目录结构

```
app/
  core.py                 # 核心:DiskImage(块IO/打洞/FIEMAP分配查询/区间核对)、ReclaimManager
  app.py                  # Flask 路由、回读校验、/api/audit
  run_server.py           # waitress 启动器
  make_sample_image.py    # 样例盘生成器(写零占盘块 + 可选预分配段 + 稀疏洞)
  templates/index.html    # 控制台页面(1 秒轮询状态、区间核对卡片)
  requirements.txt
  Dockerfile
tests/
  test_core.py            # 核心逻辑 8 项(打洞/暂停/冲突/失败标记)
  test_web.py             # Flask 层 5 项
  test_conflict_http.py   # HTTP 下 wait/skip 冲突、失败标记 3 项
  test_audit.py           # 区间核对 9 项(三类分类/连续区间/分页/降级/不支持/重试)
  test_audit_http.py      # 核对 HTTP 7 项(校验/并发交错/打洞/降级/501)
  e2e_http_check.py       # 整理流程的端到端核对
  e2e_audit_check.py      # 区间核对的端到端核对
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
| GET | `/api/status` | 状态、实际占用 `allocated_bytes`、跳过块、失败块、分配信息可用性与来源(`allocation_supported/allocation_source/allocation_degraded`) |
| GET | `/api/blocks/<n>` | 读块 JSON(含 `all_zero`、完整 `hex_full`);`?raw=1` 取二进制 |
| PUT | `/api/blocks/<n>?policy=wait\|skip` | 写 4096 字节,返回 `written/skipped/readback_ok` |
| GET | `/api/audit?start=<块>&count=<块>` | 区间核对(≤256 块),返回三类连续区间 `ranges`、逐块 `blocks`、`summary`、来源与 `degraded` 标记 |
| POST | `/api/reclaim/start?policy=wait\|skip` | 扫描并在释放前暂停 |
| POST | `/api/reclaim/pause` `/resume` `/cancel` | 暂停(块边界)/继续/取消 |

`/api/audit` 状态码:`200` 正常;`400` 入参非法(块数超 256、越界);`409` 区间持续变化
建议重查;`501` 底层文件系统无法提供分配信息(响应含 `reason`)。

## 区间核对的一致性与降级

- **同一时点**:核对开始即按块号升序获取范围内全部块锁,网页写块与后台打洞都会在
  块锁上排队,因此返回的分配表与读回字节对应同一时点;范围外块不加锁,读写照常。
- **双快照重试**:持锁后仍取两次分配信息并两次读回比对,若期间文件被本服务之外的
  进程改动导致不一致,自动重试;连续 3 次不一致返回 409 提示重查。
- **分配来源**:首选 FIEMAP(可识别 unwritten 预分配);FIEMAP 返回 EOPNOTSUPP/
  ENOTTY/EINVAL 时回退 `lseek(SEEK_DATA/SEEK_HOLE)` 并标记 `degraded`。降级来源
  区分不出 unwritten 预分配段,这类块可能被归为空洞,页面黄条与核对结果均会提示。
- **完全不支持**:两者都失败(如部分网络文件系统)时返回 501,页面黄条说明原因,
  镜像本身的块读写、打洞整理不受影响。

## 测试

```bash
python -I tests/test_core.py
python -I tests/test_web.py            # 需 Flask,可用 TEST_DEPS 指定依赖目录
python -I tests/test_conflict_http.py
python -I tests/test_audit.py          # 需支持 FIEMAP/SEEK_DATA 的文件系统,如 ext4
python -I tests/test_audit_http.py
BASE=http://127.0.0.1:8000 python -I tests/e2e_http_check.py
BASE=http://127.0.0.1:8000 python -I tests/e2e_audit_check.py
```

带预分配段与稀疏洞的样例盘(供端到端核对):

```bash
python app/make_sample_image.py --path /tmp/audit.img --blocks 256 \
    --zero-start 10 --zero-end 64 \
    --prealloc-start 128 --prealloc-len 16
# 块 10..63 写零占盘;块 128..143 fallocate 预分配(占盘、读零、未写入);其余非零
```

## 已知限制(余项)

- 仅服务单个镜像(`IMAGE_PATH`),多镜像需多实例;镜像长度须为 4096 的整数倍。
- 打洞要求底层文件系统支持 `fallocate`;不支持时按失败块处理,不做自动回退复制。
- 区间核对依赖文件系统分配信息:FIEMAP 不可用时降级到 SEEK_DATA/SEEK_HOLE,
  降级来源看不到 unwritten 预分配段(实测 Linux 6.8 ext4 上 SEEK_DATA 不报告这类
  extent),预分配未写入块可能被归为空洞,结果已用 `degraded` 与页面黄条标明;
  两者都不可用时 `/api/audit` 返回 501,不再给出分配分类。
- FIEMAP 单次最多 256 个 extent,实现按最后 extent 末尾自动分页续查;极碎镜像
  (extent 数远超块数)下核对耗时随 extent 数增长。
- 核对通过块锁只能挡住本服务进程内的网页写块与后台打洞;若同一文件被其他进程/
  主机并发改写,靠双快照比对发现并返回 409 提示重查,不做跨进程强制互斥。
- 页面块编辑器使用整块十六进制文本(8192 字符),面向值班核对场景,未做二进制上传表单。
- 无鉴权,默认绑定部署在内网;对外暴露需自行加认证。

# 片库自动扫描与长片断点恢复

团队服务默认每 900 秒检查已登记片库。个人服务默认关闭定时检查。`serve --scan-interval SECONDS` 可以调整间隔，`0` 关闭定时检查。管理员仍可手动触发扫描。自动和手动任务均调用 `Catalog.scan`，复用它对素材、字幕和缺失向量的增量检查。

管理员调用 `POST /api/libraries/{library_id}/scan` 后会收到 HTTP 202 和 `job_id`。`GET /api/libraries` 会在调用者可见的片库中返回当前状态。在线片库扫描期间会返回 `scan_progress`，在线片库发生扫描错误并等待退避时会返回 `scan_retry_at`。

共享库扫描保留暂不可读素材的目录记录及手动片段。浏览与搜索会隐藏失效文件，挂载恢复后可继续校验已有记录。

队列和窗口检查点存放在服务的本地数据目录。媒体可以位于 NAS。服务重启后应沿用同一个 `--data-dir`，这样已提交的任务和已编码窗口都能恢复。

## 队列接入

实例化一次 `ScanJobs`，在其他服务资源初始化完成后启动。扫描回调在单独的一个工作线程执行。定时器在该线程检查到期时间，首次启用时立即检查已有片库，重启后按上次检查时间恢复。长时间离线后只补一次检查。长片占用工作线程时，其他片库排队等待。

```python
from cueback.index_checkpoint import WindowCheckpoints
from cueback.scan_jobs import ScanJobs

state_db = data_dir / 'scan-jobs.sqlite3'
checkpoints = WindowCheckpoints(state_db)

def scan_library(library_id, report_progress, *, source):
    # 团队服务在此沿用 directories.checked，复核该库的已登记目录。
    return catalog.scan(library_id, encoder=encoder, checkpoints=checkpoints,
                        progress=report_progress, prune_missing=False)

jobs = ScanJobs(state_db, scan_library,
                list_libraries=lambda: (row['id'] for row in catalog.libraries(details=False)),
                interval_seconds=900)
jobs.start()
job = jobs.enqueue(authorized_library_id)
current = jobs.get(job['id'])
recent = jobs.list_jobs(library_id=authorized_library_id, limit=1)
```

`enqueue` 提交成功后返回任务字典。每库最多一个 `pending` 或 `running` 任务，后台定时、重复点击和退避期间的手动请求共用同一个任务 ID。已结束的库再次入队时会生成新 ID。HTTP 入口在入队和读取状态前继续检查片库权限。

| 字段 | 含义 |
| --- | --- |
| `id`、`library_id`、`source` | 任务 ID、所属库、首次入队来源 `manual` 或 `scheduled` |
| `status` | `pending` 排队或等待重试，`running` 扫描中，`succeeded` 成功，`failed` 重试耗尽 |
| `progress` | 最近一次 `report_progress(mapping)` 提交的 JSON 对象。Catalog 提供文件计数，编码期间另有当前影片的 `windows_done` 和 `windows_total` |
| `attempts`、`retries` | 已开始的执行次数、因扫描失败而安排的重试次数 |
| `error` | 最近一次失败的简短消息。后续重试成功时仍可用于诊断 |
| `available_at` | 任务处于 `pending` 时最早可再执行的 Unix 秒时间戳 |
| `created_at`、`updated_at`、`started_at`、`finished_at` | 创建、最近变更、本轮开始和最终结束的 Unix 秒时间戳 |

`get` 找不到任务时返回 `None`。`list_jobs` 从新到旧，默认 100 条，单次最多 1000 条。默认保留最近 500 个已结束任务。进行中的任务单独保留。进度每次替换整个快照，限 16 KiB。错误最多 2048 个字符。

扫描抛出异常或返回 `status='offline'` / `status='error'` 时进入退避。默认首次失败后等待 5 秒，后两次分别等待 10、20 秒。可调整 `backoff_seconds`、`max_backoff_seconds` 和 `max_retries`。定时请求保留退避时间，其他到期任务可继续执行。管理员手动重试会将原任务提前至当前时间，错误和已用重试次数继续保留。进程异常退出时，最新进度、错误及重试时间保存在 SQLite 中。下一任工作线程领取所有权后，将原来 `running` 的任务恢复为 `pending`。恢复中断本身不消耗失败重试次数。

`jobs.stop()` 唤醒空闲线程并等待正在执行的回调退出。Catalog 在文件或窗口边界上报进度，报告器在关停时先提交快照，再抛 `ScanInterrupted` 将任务放回队列。回调应透传此异常。带时间上限的 `jobs.stop(timeout=...)` 返回是否已经退出。模型资源在返回 `True` 后释放。每项完成的请求和每个持久化窗口均有独立短事务。

同一状态库只有一个工作线程可取得旁路 `.worker` 文件的 SQLite 写锁。进程退出后操作系统释放该锁。它与队列写事务、Catalog 发布事务分属不同文件。搜索走 Catalog 的已发布快照，可在长片扫描和排队时继续读取。共享模型的查询沿用编码器已有的逐次推理调度。

## 窗口检查点接入

`WindowCheckpoints.open` 的六个参数取自本次 Catalog 扫描。`root_key` 是已登记根目录的设备和 inode 身份。`media_revision` 是素材内容修订，`file_signature` 是本次扫描核实的文件签名。`asset_id` 区分同库里的不同影片。模型指纹沿用 `_fingerprint(encoder)`。重启后，这些值与窗口起止毫秒必须全部相同才能命中。

```python
film = checkpoints.open(library_id=library_id, root_key=root_key, asset_id=asset_id,
                        media_revision=revision, file_signature=file_sig,
                        model_fingerprint=fingerprint)

# 在 _index_vectors 的 _windows 循环内，沿用 Catalog 的文件签名检查。
data = film.get(start, end, dimensions=dimensions)
if data is None:
    unit = _encode_clip(encoder, source, start, end, file_sig)
    if dimensions is not None and len(unit) != dimensions:
        raise ModelError('同一模型指纹产生了不同维数的向量')
    data = struct.pack(f'<{len(unit)}f', *unit)
    film.put(start, end, data)
if dimensions is None:
    dimensions = len(data) // 4
db.execute('INSERT INTO staged_vectors VALUES (?,?)', (clip_id, data))
```

命中返回与 Catalog 相同的归一化 little-endian float32 字节串，读取时核对范围、维数和校验和。只有经过整个影片的循环、再次核对源文件、并在现有 `_publication` 事务中校验扫描令牌、根目录、模型维数并提交后，窗口才成为可查询向量。`film.discard()` 紧跟在该事务成功退出之后。进程在发布前中断，已存窗口留给下一轮。在发布后、清理前中断，Catalog 的缺失向量检查会跳过已完成影片，遗留缓存按过期时间和容量回收。

默认全库共享 256 MiB 向量净载荷上限、50,000 窗上限，窗口提交后保留最多 7 天。实际 SQLite 文件还包含页、索引、队列与 WAL。`WindowCheckpoints(..., max_bytes=..., max_windows=..., max_age_seconds=...)` 可调整预算。每次清理事务最多删除 64 窗，启动及写入时清理，也可主动调用 `checkpoints.cleanup()`。删除的页可被 SQLite 后续写入复用。

容量紧张时优先保留当前长片已完成的窗口，无法容纳的下一窗仍可写入 Catalog 的 TEMP 暂存区。检查点读写遇到锁竞争最多等待约 150 毫秒，`get` 可返回 `None`，`put` 可返回 `False`。此时继续本轮编码和原子发布。重启后可能需重算未被缓存、已过期或已被回收的窗口。

## 本地回归

```sh
python3 -B -m unittest discover -s tests -p test_scan_jobs.py -v
```

测试使用临时媒体目录、固定时长和两维测试编码器。一个子进程在长片前两窗提交后强制退出，重启时同模型查询仍能搜到旧片。随后只编码第三窗，三个窗口共同发布。另一个测试在服务运行后添加文件，验证定时扫描只探测和编码新增影片。回归不依赖 NAS、GPU 或模型下载。

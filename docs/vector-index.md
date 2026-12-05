# 可选 USearch 向量检索

## 服务试用

安装可选依赖后，在已有 EmbeddingGemma 2 的个人助手或团队服务上用 `--vector-index usearch` 启动。默认 `exact` 对完整授权范围做精确遍历。

```sh
python -m pip install -r requirements-accelerator.txt
python -m cueback serve --model /path/to/model.litertlm --vector-index usearch
```

服务启动和片库扫描成功后可预热进程内索引。后台线程按片库和模型指纹从只读 SQLite 快照串行构建。索引尚未就绪或已失效时，查询在当前授权范围内做精确检索，并为缺少的索引请求后台构建。候选只来自查询授权范围内的片库，并回到同一个 SQLite 快照中检查所属片库和素材版本，用 768 维原始向量复排。命中字幕及片名的证据仍参与排序。依赖不可用、窗口向量不完整、容量超限或重排后不足请求条数时，也走精确检索。

每库上限为 50,000 窗，每次查询最多使用 8 库，总索引预算为 256 MiB。后台队列最多等待 32 个片库及模型组合，队列满时由后续查询补充预热。构建前预留估算空间，并在每批添加向量后核对原生内存用量。发布前重新核对目录文件、SQLite 数据版本和片库修订，完整且仍有效的图才会发布。索引只在同一服务进程内复用，团队客户端无需安装 USearch。服务关闭时丢弃待处理任务，当前任务在批次间检查停止信号，线程退出后释放索引和 SQLite 连接。团队服务的实片质量和入库期间尾延迟尚待验证。

服务使用 `LiveCandidates(database, background=True)`。服务端可调用 `enqueue(library_id, fingerprint)` 预热已登记的库和当前模型。具体请求的候选范围仍由 `Catalog.search` 的授权快照决定。直接构造 `LiveCandidates(database)` 保留同步行为，供现有测试和基准脚本使用。

### 实际目录查询对照

Linux x64，USearch 2.26.6，10,000 条 768 维合成向量、20 条预编码查询。两路均经 `Catalog.search` 的授权范围、重排、文件身份检查与时间区间去重。热查询 P95 从约 857 ms 降到 108 ms，约 7.9 倍。平均 Recall@100 为 99.6%，最低 99%。这组数据使用保留的同步 API，首个请求耗时 17.65 秒，包含建图时间。后台模式的首查询和构建期间尾延迟需要单独测量。这个对照使用预编码合成向量，未测真实文本编码、媒体播放、网络或影片检索质量。

```sh
python -B scripts/vector_index_bench.py --live --count 10000 --dimensions 768 --queries 20 --top 100
```

## 磁盘索引原型 API

下面的磁盘快照原型供离线实验使用，采用独立的 `VectorIndex` 接口。

```python
from cueback.vector_index import VectorIndex

index = VectorIndex.from_catalog(catalog, cache_dir=None)
allowed = ["library-id-already-authorized-by-server"]

info = index.refresh(
    ["library-id-already-authorized-by-server"],
    encoder,
    allowed_library_ids=allowed,
)

outcome = index.search(
    query,
    ["library-id-already-authorized-by-server"],
    limit,
    encoder,
    allowed_library_ids=allowed,
)

if outcome.exact:
    results = list(outcome.catalog_results)
else:
    candidates = list(outcome.candidates)  # 交给现有 Catalog 排序层
```

`allowed_library_ids` 是必填的具体库 ID 集合，不接受通配符。调用方必须先从
`Access`/会话权限解析出该用户的库授权，不能让用户输入直接充当这个集合。请求的
`library_ids` 必须是授权集合的子集，否则立即抛出 `PermissionError`，不进入精确
回退。

`SearchOutcome.backend` 为 `"usearch"` 时，`candidates` 是**视频窗口候选**，带
`clip_id/library_id/asset_id/revision/start_ms/end_ms/similarity`；为 `"catalog"`
时，`catalog_results` 是 `Catalog.search` 的安全精确结果，`fallback_reason` 标明
回退原因。没有 USearch、索引损坏、缓存失效、建索引失败或查询期间发现数据变化时都走
这个回退。主动传入非法 ACL 仍然抛错，不会被回退掩盖。

`refresh` 返回每个已授权库的 `IndexInfo`。USearch 未安装时返回
`backend="catalog"` 的状态，不创建索引，也不要求安装依赖。`backend_status()` 可
用于启动日志。

## 可复现证据

以下数据来自 2026-12-02 的本机 POC 运行，不是生产基准：

- Python 3.14.4，Linux x86-64，12 个逻辑 CPU
- USearch 2.26.6，NumPy 2.5.5
- 10,000 个 768 维、确定性正态随机并 L2 归一化的合成向量
- 20 个确定性查询，`recall@100` 按 ANN 与精确 NumPy 余弦的 top-100 交集计算
- 索引参数：`cos`、`f32`、`connectivity=64`、`expansion_add=512`、
  `expansion_search=512`

同一命令独立运行三次，取中位数（括号内为三次范围）：

| 指标 | 中位数（范围） |
| --- | ---: |
| ANN `recall@100` 均值 | 0.9965（0.9940–0.9975） |
| 单次查询 `recall@100` 最小/最大 | 0.9800 / 1.0000 |
| 冷建立索引 | 9.043 s（8.481–10.638 s） |
| 热建索引（校验并复用缓存） | 0.109 s（0.087–0.115 s） |
| 冷查询（首次载入索引） | 0.178 s（0.147–0.189 s） |
| 热查询均值 | 0.054 s（0.045–0.065 s） |
| NumPy 精确 top-100 参照 | 0.005 s（0.004–0.008 s） |
| catalog 式 SQLite + Python 精确语义扫描 | 0.829 s（0.684–0.831 s；每次运行取 3 个样本） |

这里的磁盘索引热查询包含来源签名、候选行、候选向量摘要和素材文件校验。清单载入和校验成本随片段数增长。表中的精确 Python 扫描只测语义遍历。服务使用上文的独立进程内候选路径，采用同一 SQLite 事务提交的库代次和随机修订标记检查索引新旧。两组实验都使用合成向量，真实影片的邻域分布与召回率仍需另测。

另一次同机配对测试先将 10,000×768 个 FP32 向量（30.72 MB）常驻为 NumPy 数组，再对同一组三条查询比较精确 top-100。NumPy 点积与 SQLite 逐行解包的结果集合完全一致，三条查询的平均耗时分别约 2.7 ms 与 652.9 ms，约 242 倍。此对照只测语义向量扫描，数组是预加载、NumPy 可使用多核，SQLite 逐行读取并在 Python 计算；没有计数组构建、访问权限过滤、文件校验、查询编码或播放器。样本仅三条，不能代表端到端加速或尾延迟。它说明对中小热集优先测试连续内存和 SIMD/BLAS 是值得做的，按同质量同时测峰值内存与冷启动。

复现命令：

```bash
# 依赖只安装到工作区外的用户缓存；pyproject.toml 未改。
python3 -m venv ~/.cache/cueback-vector-poc/venv
~/.cache/cueback-vector-poc/venv/bin/python -m pip install -r requirements-accelerator.txt

~/.cache/cueback-vector-poc/venv/bin/python -B \
  scripts/vector_index_bench.py \
  --count 10000 --dimensions 768 --queries 20 --top 100
```

脚本默认在系统临时目录创建合成目录数据库、索引和查询缓存，不写入仓库。没有
USearch 时脚本报告依赖不可用并以 2 退出；应用侧仍可使用 `VectorIndex.search` 的
精确回退。

## 快照、版本与失效

索引缓存按 `(library_id, model_fingerprint)` 分区：

- `index_version`、缓存格式、度量/量化/构图参数和 USearch 版本不匹配时拒绝旧索引。
- `model_fingerprint` 来自现有编码器，不匹配就换一套索引，绝不把旧模型向量混入新
  查询。
- `shape_digest` 覆盖库路径/根标识/状态、资产版本/文件签名/字幕签名、窗口 ID、
  起止时间、标题和向量字节长度。
- `data_digest` 覆盖全部窗口向量的 SHA-256。
- 数据库和 WAL 的 inode、大小、mtime、ctime 组成来源签名；只有来源签名与当前
  一致时才直接信任缓存。否则重新构建；构建期间来源变化则重试，避免发布旧快照。
- 查询结束前在新的只读快照中重新核对候选行、当前模型指纹、资产版本、向量 SHA-256
  和素材文件身份。任何一项不匹配都回退到精确 `Catalog.search`。

这些组合防护覆盖了未同步删除、重新扫描前的旧向量、模型换代、索引损坏和发布过程中
的半成品。生成的旧 generation 目录不会自动回收，避免删除正在被其他进程读取的文件。

## ACL 与锁

- 每个库独立建一个 USearch 索引，查询只打开请求的库索引，再按相似度合并；不会把
  不同库放进同一图，也不会用“先查全库再过滤”的方式处理权限。
- 请求库必须先通过 `allowed_library_ids` 子集检查；候选返回前再次要求其
  `library_id` 属于请求范围。
- 单个库的构建、缓存复用和发布都在 `fcntl.flock`（POSIX）或
  `msvcrt.locking`（Windows）的文件锁内进行，并叠加进程内线程锁。
- 新 generation 的索引、manifest 和文件摘要全部写完并 `fsync` 后，才用原子
  `os.replace` 切换当前指针。失败时旧指针保持不变；搜索不会退回读取过期指针。
- 索引文件载入前校验 SHA-256；载入失败、构建失败或并发变化都走精确回退。

本地缓存目录权限为仅当前用户可访问。默认位置在工作区外：

- Linux：`$XDG_CACHE_HOME/cueback/vector-index` 或
  `~/.cache/cueback/vector-index`
- macOS：`~/Library/Caches/CueBack/vector-index`
- Windows：`%LOCALAPPDATA%\CueBack\vector-index`
- 可用 `CUEBACK_VECTOR_INDEX_DIR` 覆盖

## 验证命令

CPU 单元测试覆盖冷查询的精确回退、预热、并发修订、容量预算、关闭时取消任务，以及 ACL、磁盘索引完整性和锁串行化。安装 NumPy 后会运行模拟 USearch 后端，安装 USearch 后也会验证原生后台索引的候选范围。

```bash
python3 -B -m unittest tests.test_vector_index tests.test_live_candidates -v
```

真实 USearch 的 10,000 向量 `recall@100` 测试需要显式开启：

```bash
CUEBACK_TEST_USEARCH=1 \
  ~/.cache/cueback-vector-poc/venv/bin/python -B \
  -m unittest tests.test_vector_index.USearchRecallTests -v
```

## 磁盘原型的已知边界

- `VectorIndex` 提供离线候选。服务使用上文的 `LiveCandidates` 和 `Catalog.search` 处理授权、词法匹配、字幕证据、素材身份校验和最终排序。
- 召回基准使用合成向量，真实影片和多租户并发下的质量需要单独验证。
- 磁盘原型的热路径仍解析 manifest 并校验候选。跨进程读缓存、旧 generation 自动清理和崩溃恢复尚待实现。
- 索引缓存使用本地单机文件。卸载卷和 NAS 原生 ACL、对象存储及分布式一致性尚待验收。

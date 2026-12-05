# 可选 USearch 向量检索

## 服务试用

安装可选依赖后，在已有 EmbeddingGemma 2 的个人助手或团队服务上用 `--vector-index usearch` 启动。默认 `exact` 对完整授权范围做精确遍历。

```sh
python -m pip install -r requirements-accelerator.txt
python -m cueback serve --model /path/to/model.litertlm --vector-index usearch
```

服务在已授权的每个在线片库内按模型指纹构建进程内索引。候选回到同一个 SQLite 快照中，重新检查所属片库和素材版本，用 768 维原始向量复排。命中字幕及片名的证据仍参与排序。依赖不可用、窗口向量不完整、容量超限或重排后不足请求条数时，改用精确检索。

目前每库上限 50,000 窗、每次最多 8 库，总索引预算 256 MiB。第一次合适的请求会同步建图，目录变更后也可能重建。只在服务进程热态复用，团队端无需安装 USearch。团队服务的实片质量和入库期间尾延迟尚待验证。

### 实际目录查询对照

Linux x64，USearch 2.26.6，10,000 条 768 维合成向量、20 条预编码查询。两路均经 `Catalog.search` 的授权范围、重排、文件身份检查与时间区间去重。热查询 P95 从约 857 ms 降到 108 ms，约 7.9 倍。平均 Recall@100 为 99.6%，最低 99%。第一个请求包含现场建图，耗时 17.65 秒。这个对照不含真实文本编码、媒体播放或网络，也没有用它推断真实影片质量。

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
的半成品。旧目录会保留，供已读到旧指针的查询使用。切换失败也可能留下完整的新目录。
重复重建会增加磁盘占用，离线原型目前没有自动回收机制。

## ACL 与锁

- 每个库独立建一个 USearch 索引，查询只打开请求的库索引，再按相似度合并；不会把
  不同库放进同一图，也不会用“先查全库再过滤”的方式处理权限。
- 请求库必须先通过 `allowed_library_ids` 子集检查；候选返回前再次要求其
  `library_id` 属于请求范围。
- 单个库的构建、缓存复用和发布都在 `fcntl.flock`（POSIX）或
  `msvcrt.locking`（Windows）的文件锁内进行，并叠加进程内线程锁。
- 每次重建都把索引和清单写入新目录，完成文件同步后，再通过 `os.replace` 切换当前指针。
  切换前失败时，旧指针和它引用的文件保持可读。已经读到旧指针的查询仍能打开原来的目录，
  并按来源签名校验新旧。每个缓存目录内，同一片库和模型组合在进程中最多保留一个已载入的索引。
- 指针上限为 64 KiB，清单上限为 128 MiB。读入时按已打开文件的大小取数据，
  发布前检查序列化后的大小。缓存文档无效时，刷新会按目录数据库重建。
  文件名若被目录占用，刷新会报告写入错误。重建结果超限时保留当前指针。
- 冷载入校验 SHA-256 后，将同一份字节交给 USearch。64 MiB 以内使用内存，其余使用
  私有临时文件并在载入后清理。已载入的图仅在文件签名一致时复用。载入失败、构建失败
  或发现索引文件在载入期间变化时，回退到精确检索。

本地缓存目录权限为仅当前用户可访问。默认位置在工作区外：

- Linux：`$XDG_CACHE_HOME/cueback/vector-index` 或
  `~/.cache/cueback/vector-index`
- macOS：`~/Library/Caches/CueBack/vector-index`
- Windows：`%LOCALAPPDATA%\CueBack\vector-index`
- 可用 `CUEBACK_VECTOR_INDEX_DIR` 覆盖

## 验证命令

无依赖的单元测试覆盖 ACL、只读快照、模型指纹、版本/资产失效、删除向量、损坏索引、
失败发布和锁串行化：

```bash
python3 -B -m unittest tests.test_vector_index -v
```

真实 USearch 的 10,000 向量 `recall@100` 测试需要显式开启：

```bash
CUEBACK_TEST_USEARCH=1 \
  ~/.cache/cueback-vector-poc/venv/bin/python -B \
  -m unittest tests.test_vector_index.USearchRecallTests -v
```

## 已知边界

- 这是候选内核，不是完整的 `Catalog.search` 替代品；词法匹配、字幕时间和最终融合
  仍由 catalog 负责。
- 合成向量只验证工程与近似召回，未证明真实模型、真实影片或多租户并发下的效果。
- 热查询每次读取当前指针和清单，并重新核对候选。清单字节完全相同时复用解析结果，
  进程内最多保留两份清单，单份原文上限 16 MiB。
- 未实现后台重建队列、跨进程读缓存、generation 自动 GC、监控指标或崩溃恢复。
- 索引缓存是本地单机文件；没有对卸载卷/NAS 原生 ACL、对象存储或分布式一致性做
  验收。
- 由于写入范围限制，本 POC 没有接入 `catalog.py`/`server.py`。接入时必须保留
  `Access` 计算出的授权集合，并在最终返回前沿用 catalog 的素材身份校验。

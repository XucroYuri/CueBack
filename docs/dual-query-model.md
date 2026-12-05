# 建库期间使用独立查询模型

服务默认在扫描和查询之间共享一个模型实例。建库时，如果已有片库需要继续响应语义查询，可以让同一服务进程额外加载一个专用于文本查询的实例。扫描仍使用原实例，正在编码的视频窗口可以与旧库的查询并行。多个语义查询共用这个查询实例。

团队此前在 2 CPU、4 GiB 限制下同时运行真实模型的 `encode_clip` 和 `encode_query`，测得查询编码耗时 0.425 秒，进程峰值 RSS 3533 MiB。端到端搜索还包括鉴权、目录读取和排序，容量规划也需计入 FFmpeg 等子进程的开销。

## 启用与确认

沿用当前服务的片库数据目录、团队配置和监听参数，在 `serve` 命令上加入 `--separate-query-model`，或在服务进程环境中设置 `CUEBACK_SEPARATE_QUERY_MODEL=1`。以下两条命令任选一条，变量分别指向现用的数据目录、团队配置和已校验的本机权重。权重与运行时的准备步骤见[模型说明](model.md)。

```sh
python -m cueback serve --data-dir "$data_dir" --team-config "$team_config" \
  --model "$model" --separate-query-model

CUEBACK_MODEL="$model" CUEBACK_SEPARATE_QUERY_MODEL=1 \
  python -m cueback serve --data-dir "$data_dir" --team-config "$team_config"
```

环境开关只接受精确的 `0` 或 `1`。未设置等同于 `0`，空串、空白、`true` 等其他值会使启动失败。命令行开关可以与 `0` 同用，仍会校验环境值。启用独立查询必须提供 `--model` 或 `CUEBACK_MODEL`。要恢复共享模式，移除命令行开关，把环境开关移除或设为 `0`，然后重启服务。

使用已有登录会话或团队凭证请求 `GET /api/capabilities`，读取 `query_model_mode`。

| `query_model_mode` | `model_enabled` | 含义 |
| --- | --- | --- |
| `none` | `false` | 未加载模型，支持片名和字幕检索 |
| `shared` | `true` | 扫描和查询共享一个实例 |
| `separate` | `true` | 扫描和查询各使用一个实例，两个实例的 `model_fingerprint` 相同 |

两次加载都向 `make_encoder` 传入同一个解析后的权重文件，各自校验权重和运行时。第二次加载失败或两个指纹不一致时，服务在监听前退出，释放已取得的实例。应用记录失败的操作，省略模型权重路径。同指纹的已有片库向量可跨模式、跨重启复用。搜索仍在授权的在线片库及请求指定的范围内进行。范围内尚无当前指纹的已提交向量时，片名和字幕仍可检索。`--vector-index usearch` 可以与独立查询同时启用。

## 集成与退出

Python 调用方可用 `Application(data_dir, team_config, encoder=scan, query_encoder=query)` 注入已加载的实例，或传 `model_path=model, separate_query_model=True` 让应用加载权重。应用接管传入实例的生命周期，包括初始化失败时的清理。省略 `query_encoder` 会复用 `encoder`。每个独立运行的 `Application` 应拥有自己的实例。

CLI 在主线程处理 `SIGTERM` 和 `SIGINT`。收到信号后，服务停止接收请求，让已进入查询的线程和正在执行的扫描任务完成，再释放模型。正在扫描大型片库时，退出可能需要等到该次扫描结束。嵌入宿主运行 `Server` 时，宿主负责停止监听并调用 `Application.close()`。重复或并发关闭只会对每个模型执行一次 `close()`。

## 本地回归

```sh
python -B -m unittest discover -s tests -p test_dual_query.py -v
```

测试使用临时 SQLite 目录、回环 HTTP 服务和可阻塞的假编码器。它在一个库的 `encode_clip` 尚未释放时查另一个库，验证真实语义命中、授权范围、指纹隔离，并覆盖开关解析、分阶段加载失败、实例关闭及重启复用。

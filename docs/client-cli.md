# CueBack 客户端 CLI 与 Agent Skill

`cueback` 是团队服务的独立客户端。Linux 和 macOS 可直接运行对应的原生可执行文件。索引、模型和预览转码由团队服务提供。服务器上的管理命令可继续用 `python -m cueback serve` 和 `python -m cueback team-token`。

## 安装

使用当前打包脚本生成的 Linux、macOS 团队桌面包内含 CLI。在启动器展开“Agent 命令行”可查看终端入口。已验证的旧版 macOS GUI 安装包 `e11ee56` 可连接新服务；它需要搭配相同架构的独立 CLI。这轮 macOS CLI 已交叉编译，含 CLI 的新 DMG 仍待原生构建和安装验收。

| 安装包 | 终端入口 |
| --- | --- |
| Linux 团队 DEB | `/usr/bin/cueback --help` |
| macOS 团队 DMG | `"/Applications/CueBack Team.app/Contents/MacOS/cueback" --help` |

macOS 使用实际的应用安装路径。可将其中的 `cueback` 复制到 `~/.local/bin`，并将该目录加入 `PATH`。若 `cueback` 指向安装过的服务端 Python 命令，可通过这些绝对路径使用客户端。

也可以单独分发原生 CLI。构建输出在 `client/dist/`。`uname -m` 为 `x86_64` 时选 `amd64`，为 `aarch64` 或 `arm64` 时选 `arm64`。先用同目录的 `SHA256SUMS` 核对下载文件。

| 系统 | Intel/AMD | ARM64 |
| --- | --- | --- |
| Linux | `cueback-linux-amd64` | `cueback-linux-arm64` |
| macOS | `cueback-darwin-amd64` | `cueback-darwin-arm64` |

以下命令从制品目录安装 Linux x86_64 版本。

```sh
mkdir -p "$HOME/.local/bin"
install -m 755 ./cueback-linux-amd64 "$HOME/.local/bin/cueback"
"$HOME/.local/bin/cueback" --version
"$HOME/.local/bin/cueback" skill show
```

## 认证与服务地址

```sh
cueback login --url https://media.example.org
cueback status
cueback libraries
```

先用用户名密码登录工作台，在「我的账号 → Agent 密钥」生成一把密钥。CLI 登录时在隐藏提示处粘贴该密钥，原有团队令牌也可以使用。非交互登录可用 `cueback login --url https://media.example.org --token-stdin` 接收密钥管理器的标准输出。登录成功后命令用权限为 `0600` 的本地配置文件保存服务源与令牌。Linux 文件位于 `${XDG_CONFIG_HOME:-$HOME/.config}/cueback-client/profile.json`。macOS 文件位于 `~/Library/Application Support/cueback-client/profile.json`。`cueback logout` 清除该配置，服务端账号权限由管理员管理。

自动化执行时也可让密钥管理器同时为该进程注入 `CUEBACK_URL` 与 `CUEBACK_TOKEN`。两者成对覆盖本地配置。在命令历史、Agent 对话和 URL 中均应省略令牌。服务地址由协议、主机和可选端口组成，请直接填写最终入口。CLI 遇到重定向会返回 `redirect`，HTTPS 使用操作系统信任的证书。

回环地址可使用 HTTP。只有已明确授权的可信私网或链路本地 IP 可使用其他 HTTP 入口。交互登录添加 `--allow-insecure-lan`，自动化环境设置 `CUEBACK_ALLOW_INSECURE_LAN=1`。通过 HTTP 传输的令牌可被链路设备读到，应使用受控网络上的测试凭证。团队服务的对外入口需按对应方式配置。[团队服务说明](team.md)

## 检索和预览

```sh
cueback libraries
cueback search '两个人走近窗边' --library "$LIBRARY_ID" --limit 5
cueback clip "$CLIP_ID"
cueback prepare "$CLIP_ID" --wait --timeout 90
cueback preview "$CLIP_ID" --output ./preview.mp4
cueback trim "$CLIP_ID" --start-ms 1250 --end-ms 2500
```

`$LIBRARY_ID` 取自 `libraries[].id`，`$CLIP_ID` 取自 `results[].id`。`--library` 可重复，不指定时搜索全部授权库。查询由服务端排序，默认最多 20 项，`--limit` 取 1 到 200。`cueback status` 报告 `capabilities.model_enabled`，可据此区分语义检索是否可用。`results: []` 表示没有返回匹配。片段详情可核对选中的 ID、素材版本及时间。

成功时标准输出为一行 UTF-8 JSON。`--help` 和 `--version` 输出文本，`skill show` 输出 Markdown。网络命令接受 `--timeout`，单位为秒，默认 120。失败时进程返回非零，参数错误为 2，其他为 1，标准错误输出 JSON，结构为 `{"schema_version":1,"error":{"code":"unauthorized","message":"...","http_status":401}}`。服务端没有返回 HTTP 状态时省略 `http_status`。

| 命令 | 成功 JSON 字段（均含 `schema_version: 1`） |
| --- | --- |
| `login`、`logout` | 登录返回 `url`、`profile`，退出返回 `profile_removed` |
| `status` | `url`、`capabilities`，其中包含 `mode`、`protocol`、`version`、`model_enabled`、`model_fingerprint` 和 `can_manage` |
| `libraries` | `libraries[]`，每项包含 `id`、`name`、`status`、`asset_count` 和 `clip_count` |
| `search` | `query`、`results[]` |
| `clip`、`trim` | `clip` |
| `prepare` | `id`、`state`，可能为 `preparing` 或 `ready`。`--wait` 成功时一定为 `ready` |
| `preview` | `id`、`path`、`bytes`、`sha256` |
| `skill install` | `path` |

`results[]` 和 `clip` 均含 `id`、`library_id`、`asset_id`、`revision`、`title`、`kind`、`evidence`、`preview_url` 及以下整数毫秒字段。

| 字段 | 含义 |
| --- | --- |
| `start_ms`、`end_ms` | 命中在原片的时间区间 `[start_ms, end_ms)` |
| `play_start_ms` | 预览起点，可能在命中开始之前 |
| `duration_ms` | 原片时长 |

`preview` 等待服务生成预览，将 MP4 写入尚不存在的文件。可通过返回的 SHA-256 校验下载，通过 `ffprobe` 比较视频时长和 `(end_ms - play_start_ms) / 1000`。`preview_url` 是同源 API 路径，媒体请求仍需鉴权。`trim` 在同一源素材上创建不超过 120 秒的手动区间，返回可用于预览的独立 ID。工作台生成的 Agent 密钥可搜索、查看片段详情及准备、下载预览。需要手动截取时，成员可在已登录的网页工作台保存入出点。

## 导出 Skill

```sh
cueback skill show
cueback skill install
cueback skill install --dir "$HOME/.claude/skills"
```

默认安装到 `~/.agents/skills/cueback/SKILL.md`。`--dir` 指定 Skill 根目录，命令在该目录下建立 `cueback/SKILL.md`。已有相同内容时可重复运行。要替换有本地改动的文件，请先核对内容，再显式使用 `--force`。Skill 包含 Agent 的查询、时间点核对和预览验证步骤。[内置 Skill](../client/skill/SKILL.md)

## 构建与本地验证

需要 Go 1.22 或更高版本、Python 3.10 或更高版本。独立客户端构建只使用 Go 标准库，可在一台机器上生成四种目标，无需下载 Go 依赖。

```sh
python3 scripts/build-client.py
python3 -m unittest discover -s tests -p 'test_client_cli.py' -v
```

测试启动临时回环团队服务。生成样片和核对时长使用测试机上的 `ffmpeg` 与 `ffprobe`。[构建脚本](../scripts/build-client.py) · [集成测试](../tests/test_client_cli.py)

团队桌面安装包沿用原生 Tauri 构建入口。确保 Go 可执行文件在构建机 `PATH`。打包脚本会构建同架构 CLI，并从产物中执行 CLI 版本和 Skill 导出检查。

```sh
python3 scripts/team-bundle.py check
python3 scripts/team-bundle.py build --target x86_64-unknown-linux-gnu --bundles deb
python3 scripts/team-bundle.py build --target aarch64-apple-darwin --bundles app,dmg
```

Intel Mac 的目标为 `x86_64-apple-darwin`。独立 Mac 制品可在 Linux 交叉构建，实际运行验收以及签名、公证和 DMG 打包应使用 macOS 构建机。[桌面打包审计](../scripts/team-bundle.py)

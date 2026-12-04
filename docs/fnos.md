# 在 x86_64 飞牛 fnOS 安装 CueBack 团队服务

[cueback-team-x86_64.fpk](../artifacts/fnos/cueback-team-x86_64.fpk) 的包版本为 `0.1.1`，由飞牛官方 fnpack 1.3.4 生成。包内含 CueBack `0.1.0` 团队服务与 Web 工作台、CPython 3.12.15、LiteRT-LM 0.20.0 和启用了 libx264 的 FFmpeg/FFprobe 5.1.9。fnOS 以 `cueback_team` 包用户运行服务，无需 Docker、系统 Python、系统 FFmpeg 或联网安装依赖。EmbeddingGemma 2 权重单独准备。模型留空时仍可索引片库、检索片名和字幕、预览和续播。[模型说明](model.md) · [团队服务](team.md)

成品为本地手动安装用的无签名包。设备版本和策略决定签名提示及是否允许安装。上架包需要飞牛开发者证书。当前版本在 Debian 12 x86_64（glibc 2.36）验证，服务控制依赖 Linux 5.4 起提供的 pidfd。应用中心的安装界面、授权及升级、卸载行为仍需在目标 fnOS 验证。[官方手动安装](https://developer.fnnas.com/docs/quick-started/test-application/) · [官方签名说明](https://developer.fnnas.com/docs/quick-started/app-signing/)

## 首次安装

1. 在可信电脑的 CueBack 仓库运行 `python3 -m cueback team-token`。保留 `token` 供管理员登录。在 fnOS 应用中心选择「手动安装」，打开安装包、选择安装卷，将 `token_sha256` 填入原生向导。
2. 选择下表中的访问方式，填写监听 IP 和端口。端口范围为 1024–65535，默认 8312。使用同机 HTTPS 反代时，将代理的站点根路径转发至回环监听地址，并原样传递客户端的 `Host`。直接 HTTPS 使用与入口主机名匹配、客户端信任的证书链及无口令 PEM 私钥，URL 端口须与监听端口相同。
3. 按需填写媒体根目录、`.litertlm` 文件与外置数据目录的 NAS 绝对路径。媒体根目录须为可读可遍历的实际目录，路径各级使用实体目录。外置持久目录须已存在、可写、与媒体及应用安装目录分开，并使用本地文件系统。数据位置留空使用应用自己的 `var/data`。
4. 已授权的路径可在安装时核验。首次安装后才能授权时，在向导选择「安装后核验」。若安装界面提供立即启动选项，将它关闭。安装后在「应用设置 → 授权目录」给 `cueback_team` 授予媒体、模型和证书所在目录读取权限，给外置数据目录授予读写权限。提交「检查配置」并启动。授权或挂载修正后可重新检查。若待核验的路径本身填错，可卸载这次尚未启用的安装，再填写向导。恢复已有数据或升级时使用原配置。[官方用户向导](https://developer.fnnas.com/docs/core-concepts/wizard/) · [官方应用权限](https://developer.fnnas.com/docs/core-concepts/privilege/)
5. 根据下表打开 Web 工作台或连接团队客户端，用 `token` 登录。全库管理员可从向导设定的媒体根目录下选择片库并启动索引。

| 访问方式 | 向导设置 | 启动后的访问地址 |
| --- | --- | --- |
| 仅 NAS 本机（默认） | 回环 IP，如默认 `127.0.0.1` 或 `::1` | 从 NAS 本机打开 `http://127.0.0.1:8312` 或对应的回环地址和端口 |
| 同机 HTTPS 反代 | 回环 IP，加上浏览器使用的 HTTPS 站点根地址 | 打开所填 HTTPS 地址，例如 `https://cueback.example.net` |
| 直接 HTTPS | NAS 监听 IP、HTTPS 站点根地址、证书链与私钥路径 | 打开所填 HTTPS 地址，例如 `https://cueback.example.net:8312` |
| 可信内网 HTTP | NAS 当前网卡的私有 IPv4、IPv4 链路本地或 IPv6 ULA 地址 | `http://所填IP:端口`，IPv6 URL 使用方括号。令牌随 HTTP 明文传输，仅用于可信网段，避免端口转发 |

包只绑定明文模式中所选的地址。向导的内网 HTTP 模式要求在当前网卡上实际配置该私有地址，并拒绝通配监听、公网地址与非本机地址。若网卡地址变化，可由管理员更新原配置并检查后重启。应用中心负责运行控制，工作台和客户端使用表中的地址。脚本命令 `main entrypoint` 在 fnOS 生命周期环境中显示当前配置的入口，待授权时也可查询。

### 使用环境文件安装

在设备端可通过官方 `appcenter-cli install-fpk cueback-team-x86_64.fpk --env config.env` 使用同一向导字段。原有仅包含 `wizard_admin_sha256=<管理员摘要>` 的文件仍可用，默认生成仅回环监听、空媒体根目录与默认持久目录的配置。[官方测试流程](https://developer.fnnas.com/docs/quick-started/test-application/)

| 变量 | 值 |
| --- | --- |
| `wizard_admin_sha256` | `team-token` 生成的 64 位十六进制摘要 |
| `wizard_network_mode` | `loopback`（默认）、`proxy`、`https` 或 `lan` |
| `wizard_host`、`wizard_port` | 监听 IP 与端口，默认分别为 `127.0.0.1` 和 `8312` |
| `wizard_public_url` | `proxy` 或 `https` 模式的 HTTPS 站点根地址，其余模式留空 |
| `wizard_tls_cert`、`wizard_tls_key` | `https` 模式的证书与私钥绝对路径，其余模式留空 |
| `wizard_media_root`、`wizard_model`、`wizard_data_dir` | 可选的媒体根目录、模型文件、持久目录绝对路径 |
| `wizard_path_check` | `now`（默认）安装时核验，`after_grant` 保存输入并在授权后核验 |

## 现有部署与配置管理

应用 ID 保持 `cueback-team`。有现存配置的安装或升级会保留原文件与数据；恢复了其中一份配置时，安装回调沿用旧版默认值补齐缺失的文件。以下入口由 fnOS 指向所选卷。[官方应用框架](https://developer.fnnas.com/docs/core-concepts/framework/)

| 路径 | 用途 |
| --- | --- |
| `/var/apps/cueback-team/target` | 已安装的应用与运行时 |
| `/var/apps/cueback-team/etc/server.json` | 监听、访问地址、模型、TLS、持久目录 |
| `/var/apps/cueback-team/etc/team.json` | 媒体根目录、成员令牌摘要与访问范围 |
| `/var/apps/cueback-team/var/data` | 默认 SQLite、索引、收藏、工作台成员授权及预览缓存 |
| `/var/apps/cueback-team/var/control/service.log` | 当前运行日志，上一次启动记录为 `service.previous.log` |

新文件的权限为 `0600`。已有部署可继续使用 `server.json` 的 `host`、`port`、`public_url`、`allow_insecure_lan`、`model`、`data_dir`、`tls_cert` 和 `tls_key` 字段。在应用设置中提交「检查配置」，然后停止并启动以应用服务参数。团队权限按请求读取，修改时请保持 `cueback_team` 可读并原子替换 `team.json`。卸载前备份应用的配置和持久数据。包脚本保留外置文件。移动或备份数据前先停止服务。

添加其他媒体根目录或成员时，可按下列结构由部署管理员更新 `team.json`。`libraries` 为工作台中登记的库 ID，`["*"]` 用于全库管理员。团队成员的库级授权由 CueBack 执行，媒体读取使用 fnOS 包用户的文件权限。[团队权限模型](team.md)

```json
{
  "roots": ["/vol1/团队媒体", "/vol2/授权归档"],
  "users": [
    {"name": "admin", "token_sha256": "<管理员摘要>", "libraries": ["*"], "manage": true},
    {"name": "editor", "token_sha256": "<剪辑成员摘要>", "libraries": [], "workspace_grants": true, "manage": false}
  ]
}
```

## 独立查询模型

默认由一个模型同时服务索引和交互查询。内存充足时可在 `server.json` 增加 `"separate_query_model": true`，保留原有的 `model` 配置，提交「检查配置」后重启。两个实例使用同一权重和指纹，已有向量可以继续使用。「连接信息」显示实际运行方式。关闭该设置并重启即可恢复单模型。[查询调度与内存实测](dual-query-model.md)

## 从当前源码构建

构建机为 Linux x86_64，需 Python 3.11+、`curl`、`tar`、`xz`。在 Debian 12 构建需 `gcc`、`make`、`pkg-config`、`dpkg-deb`。脚本先验证锁定依赖的 SHA-256，再复制当前工作区的 CueBack 源码和 Web 资源，编译 FFmpeg/FFprobe，并调用官方 `fnpack build`。FPK 版本取自包的 [manifest](../deploy/fnos/package/manifest)。FFmpeg 仅提供本地媒体处理，关闭了网络协议、采集设备及使用外部库的可选组件，libx264 随包静态链接。[依赖锁](../deploy/fnos/sources.json) · [官方 fnpack](https://developer.fnnas.com/docs/cli/fnpack/)

```sh
python3 scripts/build-fnos.py
```

在其他 Linux x86_64 主机可用装有编译工具的 Debian 12 镜像。本次构建使用本机已有的 Debian 12 工具镜像。

```sh
python3 scripts/build-fnos.py --offline --media-builder-image node:20.20.2-bookworm
```

`--offline` 使用 [构建缓存](../artifacts/fnos/cache/) 中经校验的输入及本地编译镜像。默认使用 `--nosign` 生成调试包。正式构建时传入 `--sign` 使用 fnpack 中导入的证书，或传入 `--key /safe/developer.key --cert /safe/developer.crt`。输出包括安装包、[总校验和](../artifacts/fnos/SHA256SUMS)、[内容校验和](../artifacts/fnos/PAYLOAD-SHA256SUMS)以及[对应的 FFmpeg/x264 源码及编译脚本](../artifacts/fnos/media-sources/)。发布二进制时应同时提供对应源码。fnpack 会写入生成的应用归档元数据，依赖与 CueBack 内容可复核。[FFmpeg GPL 说明](https://ffmpeg.org/legal.html)

## 本地验证

[冒烟脚本](../deploy/fnos/smoke.py) 解开实际安装包，在无外部网络的 Debian 12 容器内临时配置测试网卡地址，并以非 root UID 执行 FPK 内的生命周期脚本。应用文件、权重及媒体为只读挂载。传入已有权重可复验真实模型加载、中文语义检索、预览与 Range。省略 `--model` 则验证无模型模式。

```sh
python3 -B deploy/fnos/smoke.py
python3 -B deploy/fnos/smoke.py --model /path/to/embeddinggemma-2-740m.litertlm
```

成品为 **85,147,564 字节**，SHA-256 为 `b4f10a34ee3952356cfc71f362cfedc8f332224bf7522cafa33abe2fd550146f`。解包比对了 16 个内容校验和及 13 个向导、权限和生命周期文件，包内权重数为 0。[总校验和](../artifacts/fnos/SHA256SUMS) · [内容校验和](../artifacts/fnos/PAYLOAD-SHA256SUMS)

同一成品以 UID 1000 通过回环、HTTPS 反代、内网 IPv4/IPv6 和直接 TLS 安装，覆盖端口冲突、路径与授权失败、发布回滚、重试、部分配置恢复及升级保留。两轮均验证了令牌与库级权限、预览和原片 Range、续播、外置目录重启恢复。真实 740M 模型模式下，中文「红色画面」的语义检索把红色合成片段排在首位。[无模型记录](../artifacts/fnos/smoke-no-model.log) · [模型记录](../artifacts/fnos/smoke.log)

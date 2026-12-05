# 在 x86_64 飞牛 fnOS 安装 CueBack 团队服务

以下首次安装步骤适用于飞牛安装包 `0.1.4`。包内含 CueBack 团队服务与 Web 工作台、CPython 3.12.15、LiteRT-LM 0.20.0 和启用了 libx264 的 FFmpeg/FFprobe 5.1.9。fnOS 以 `cueback_team` 包用户运行服务，无需 Docker、系统 Python、系统 FFmpeg 或联网安装依赖。EmbeddingGemma 2 权重单独准备。模型留空时仍可索引片库、检索片名和字幕、预览和续播。[安装包](../artifacts/fnos/cueback-team-x86_64.fpk) · [从源码构建](#从当前源码构建) · [模型说明](model.md) · [团队服务](team.md)

成品为本地手动安装用的无签名包。设备版本和策略决定签名提示及是否允许安装。上架包需要飞牛开发者证书。当前版本在 Debian 12 x86_64（glibc 2.36）验证，服务控制依赖 Linux 5.4 起提供的 pidfd。应用中心的安装界面、授权及升级、卸载行为仍需在目标 fnOS 验证。[官方手动安装](https://developer.fnnas.com/docs/quick-started/test-application/) · [官方签名说明](https://developer.fnnas.com/docs/quick-started/app-signing/)

## 首次安装

1. 在 fnOS 应用中心选择「手动安装」，打开新版本安装包并选择安装卷。向导默认管理员用户名为 `admin`，也可改为 1–64 个可显示字符，首尾不能有空白。输入并确认管理员密码，至少 8 个字符，UTF-8 编码最多 1024 字节。请保存用户名和密码，启动后用它们登录工作台。
2. 选择下表中的访问方式，填写监听 IP 和端口。端口范围为 1024–65535，默认 8312。使用同机 HTTPS 反代时，将代理的站点根路径转发至回环监听地址，并原样传递客户端的 `Host`。直接 HTTPS 使用与入口主机名匹配、客户端信任的证书链及无口令 PEM 私钥，URL 端口须与监听端口相同。
3. 按需填写媒体根目录、`.litertlm` 文件与外置数据目录的 NAS 绝对路径。媒体根目录须为可读可遍历的实际目录，路径各级使用实体目录。外置持久目录须已存在、可写、与媒体及应用安装目录分开，并使用本地文件系统。数据位置留空使用应用自己的 `var/data`。
4. 首次安装选择「安装后核验」。安装器若立即启动，CueBack 会等待目录授权，随后可在「已安装」列表进入应用设置。到「应用设置 → 授权目录」给 `cueback_team` 授予素材文件夹和模型所在文件夹读取权限。使用外置数据目录时授予该目录读写权限。保存授权后提交「检查配置」，再打开工作台。若应用处于停止状态，点击「启动」。[官方用户向导](https://developer.fnnas.com/docs/core-concepts/wizard/) · [官方应用权限](https://developer.fnnas.com/docs/core-concepts/privilege/)
5. 根据下表打开 Web 工作台，输入向导中设置的管理员用户名和密码。全库管理员可从向导设定的媒体根目录中选择片库并启动索引，点击「管理成员」→「创建成员」添加账号，再从片库的「成员访问」分配权限。成员使用自己的用户名和密码登录。

| 访问方式 | 向导设置 | 启动后的访问地址 |
| --- | --- | --- |
| 仅 NAS 本机（默认） | 回环 IP，如默认 `127.0.0.1` 或 `::1` | 从 NAS 本机打开 `http://127.0.0.1:8312` 或对应的回环地址和端口 |
| 同机 HTTPS 反代 | 回环 IP，加上浏览器使用的 HTTPS 站点根地址 | 打开所填 HTTPS 地址，例如 `https://cueback.example.net` |
| 直接 HTTPS | NAS 监听 IP、HTTPS 站点根地址、证书链与私钥路径 | 打开所填 HTTPS 地址，例如 `https://cueback.example.net:8312` |
| 可信内网 HTTP | NAS 当前网卡的私有 IPv4、IPv4 链路本地或 IPv6 ULA 地址 | `http://所填IP:端口`，IPv6 URL 使用方括号。密码和令牌都随 HTTP 明文传输，仅用于可信网段，避免端口转发 |

包只绑定明文模式中所选的地址。向导的内网 HTTP 模式要求在当前网卡上实际配置该私有地址，并拒绝通配监听、公网地址与非本机地址。若网卡地址变化，可由管理员更新原配置并检查后重启。应用中心负责运行控制，工作台和客户端使用表中的地址。脚本命令 `main entrypoint` 在 fnOS 生命周期环境中显示当前配置的入口，待授权时也可查询。

`0.1.2` 若在选择「安装后核验」后弹出「媒体根目录未获授权」，可改用 `0.1.4` 修复包重新手动安装。在同一飞牛宿主的独立测试目录中，已复现旧包首次启动的这一错误，并验证修复包能在授权列表为空时完成安装回调和首次启动。补齐授权后，「检查配置」启用了原管理员账号、媒体根目录和真实模型。该验证调用包的生命周期脚本。已在同一台 NAS 通过应用中心手动安装 `0.1.4`，工作台在 `192.168.1.10:8312` 返回首页，未登录接口返回 `401`。该实例登录后的检索和播放仍待验证，图形安装页的分步截图与升级、卸载行为也尚未记录。[现场记录](team-nas-test.md#原生-014-与工作台现场巡检)

商店版本采用同一套源码，通过开发者签名、真机验证和审核后发布。[飞牛上架与开放 API 方案](fnos-publishing.md)

### 安装凭证和环境文件

通过应用中心输入密码时，fnOS 将 `wizard_admin_username`、`wizard_admin_password` 和 `wizard_admin_password_confirm` 作为环境变量传给安装脚本。CueBack 的安装回调校验两次输入并用包内 Python 生成带盐的 scrypt 哈希，写入权限为 `0600` 的 `team.json`。选择安装后核验时，暂存配置中的凭证也只有哈希或旧版摘要。[官方用户向导](https://developer.fnnas.com/docs/core-concepts/wizard/)

脚本化安装仍可用 `appcenter-cli install-fpk cueback-team-x86_64.fpk --env config.env`。原有仅包含 `wizard_admin_sha256=<管理员摘要>` 的文件仍可用，默认生成仅回环监听、空媒体根目录与默认持久目录的配置。需要使用密码时，请在应用中心输入，避免将密码保存到环境文件。旧管理员通过工作台的「使用旧访问令牌」登录。[官方 appcenter-cli](https://developer.fnnas.com/docs/cli/appcentercli/)

| 变量 | 值 |
| --- | --- |
| `wizard_admin_sha256` | `team-token` 生成的 64 位十六进制摘要 |
| `wizard_admin_username` | 可选，默认 `admin` |
| `wizard_network_mode` | `loopback`（默认）、`proxy`、`https` 或 `lan` |
| `wizard_host`、`wizard_port` | 监听 IP 与端口，默认分别为 `127.0.0.1` 和 `8312` |
| `wizard_public_url` | `proxy` 或 `https` 模式的 HTTPS 站点根地址，其余模式留空 |
| `wizard_tls_cert`、`wizard_tls_key` | `https` 模式的证书与私钥绝对路径，其余模式留空 |
| `wizard_media_root`、`wizard_model`、`wizard_data_dir` | 可选的媒体根目录、模型文件、持久目录绝对路径 |
| `wizard_path_check` | `after_grant` 保存输入并在授权后核验，`now` 用于安装前已经授予相应目录权限的部署 |

## 现有部署与配置管理

应用 ID 保持 `cueback-team`。有现存配置的安装或升级会保留原文件与数据。只恢复了 `team.json` 时，安装回调补齐默认服务配置。只恢复了 `server.json` 时，可用向导创建管理员或提供旧版摘要补齐团队配置。以下入口由 fnOS 指向所选卷。[官方应用框架](https://developer.fnnas.com/docs/core-concepts/framework/)

| 路径 | 用途 |
| --- | --- |
| `/var/apps/cueback-team/target` | 已安装的应用与运行时 |
| `/var/apps/cueback-team/etc/server.json` | 监听、访问地址、模型、TLS、持久目录 |
| `/var/apps/cueback-team/etc/team.json` | 媒体根目录、部署账号的密码哈希或令牌摘要，以及固定访问范围 |
| `/var/apps/cueback-team/var/data` | 默认 SQLite、索引、收藏、网页创建的成员账号及授权、预览缓存 |
| `/var/apps/cueback-team/var/control/service.log` | 当前运行日志，上一次启动记录为 `service.previous.log` |

新文件的权限为 `0600`。已有部署可继续使用 `server.json` 的 `host`、`port`、`public_url`、`allow_insecure_lan`、`model`、`data_dir`、`tls_cert` 和 `tls_key` 字段。在应用设置中提交「检查配置」，然后停止并启动以应用服务参数。首次安装时留空媒体目录，或后续需要新目录时，先授予该目录读取权限，再到「检查配置」填写「追加已授权的媒体根目录」。已有配置继续保留。卸载前备份应用的配置和持久数据。包脚本保留外置文件。移动或备份数据前先停止服务。

已有 `team.json` 账号继续使用原凭证。单个账号可配置 `password_hash`、`token_sha256` 或同时配置两者。已有 `token_sha256` 的管理员也可用旧令牌登录，从「我的账号」设置密码。团队成员的库级授权由 CueBack 执行，媒体读取使用 fnOS 包用户的文件权限。[团队权限模型](team.md)

## 独立查询模型

默认由一个模型同时服务索引和交互查询。内存充足时可在 `server.json` 增加 `"separate_query_model": true`，保留原有的 `model` 配置，提交「检查配置」后重启。两个实例使用同一权重和指纹，已有向量可以继续使用。「连接信息」显示实际运行方式。关闭该设置并重启即可恢复单模型。[查询调度与内存实测](dual-query-model.md)

## 从当前源码构建

构建机为 Linux x86_64，需 Python 3.11+、`curl`、`tar`、`xz`。在 Debian 12 构建需 `gcc`、`make`、`pkg-config`、`dpkg-deb`。脚本先验证锁定依赖的 SHA-256，再复制当前工作区的 CueBack 源码和 Web 资源，编译 FFmpeg/FFprobe，并调用官方 `fnpack build`。FPK 版本取自包的 [manifest](../deploy/fnos/package/manifest)。FFmpeg 仅提供本地媒体处理，关闭了网络协议、采集设备及使用外部库的可选组件，libx264 随包静态链接。[依赖锁](../deploy/fnos/sources.json) · [官方 fnpack](https://developer.fnnas.com/docs/cli/fnpack/)

```sh
python3 scripts/build-fnos.py
```

在其他 Linux x86_64 主机可用预装编译工具的 Debian 12 镜像。以下命令使用本机已有的工具镜像和构建缓存。

```sh
python3 scripts/build-fnos.py --offline --media-builder-image node:20.20.2-bookworm
```

`--offline` 使用 [构建缓存](../artifacts/fnos/cache/) 中经校验的输入及本地编译镜像。默认使用 `--nosign` 生成调试包。正式构建时传入 `--sign` 使用 fnpack 中导入的证书，或传入 `--key /safe/developer.key --cert /safe/developer.crt`。输出包括安装包、[总校验和](../artifacts/fnos/SHA256SUMS)、[内容校验和](../artifacts/fnos/PAYLOAD-SHA256SUMS)以及[对应的 FFmpeg/x264 源码及编译脚本](../artifacts/fnos/media-sources/)。发布二进制时应同时提供对应源码。fnpack 会写入生成的应用归档元数据，依赖与 CueBack 内容可复核。[FFmpeg GPL 说明](https://ffmpeg.org/legal.html)

## 本地验证

[冒烟脚本](../deploy/fnos/smoke.py) 在断网的 Debian 12 容器内配置临时网卡，并以非 root UID 执行生命周期脚本。`--source` 在临时目录组装当前源码，复用现有 FPK 中的 Python 和媒体工具。也可用 `--fpk /path/to/new.fpk` 直接检查新安装包。应用文件、模型和媒体均以只读方式挂载。传入本机已有模型权重可额外验证真实模型加载和中文语义检索。

```sh
python3 -B deploy/fnos/smoke.py --source
python3 -B deploy/fnos/smoke.py --source --model /path/to/embeddinggemma-2-740m.litertlm
```

冒烟覆盖向导密码校验、密码和旧令牌登录、网页创建成员和分配片库、升级时保留配置、凭证存储和日志、延迟授权、发布回滚，以及回环、HTTPS 反代、内网 IPv4/IPv6 和直接 TLS。媒体场景覆盖预览、原片 Range、续播和外置目录重启恢复。安装包和包内文件的 SHA-256 随构建产物提供。[总校验和](../artifacts/fnos/SHA256SUMS) · [内容校验和](../artifacts/fnos/PAYLOAD-SHA256SUMS)

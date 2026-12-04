# 在 x86_64 飞牛 fnOS 安装 CueBack 团队服务

[cueback-team-x86_64.fpk](../artifacts/fnos/cueback-team-x86_64.fpk) 使用飞牛官方 fnpack 1.3.4 生成。包内有 CueBack 团队服务与 Web 工作台、CPython 3.12.15、LiteRT-LM 0.20.0 和启用了 libx264 的 FFmpeg/FFprobe 5.1.9。运行时由 fnOS 以 `cueback_team` 包用户启动，无需 Docker、系统 Python、系统 FFmpeg 或联网安装依赖。EmbeddingGemma 2 权重单独准备。留空时提供已有目录、字幕检索和媒体功能。[模型说明](model.md) · [团队服务](team.md)

随仓库构建的成品为本地手动安装用的无签名包。支持签名校验的 fnOS 会显示相应安全提示，具体是否允许安装由设备版本和策略决定。上架包需要飞牛开发者证书。当前验证环境为 Debian 12 x86_64（glibc 2.36），运行控制使用 `/proc` 和 Linux 5.4 起提供的 pidfd。fnOS 应用中心真机安装、授权界面、升级与卸载保留行为待实机验收。[官方手动安装](https://developer.fnnas.com/docs/quick-started/test-application/) · [官方签名说明](https://developer.fnnas.com/docs/quick-started/app-signing/)

## 安装与首次配置

1. 在可信电脑的 CueBack 仓库运行 `python3 -m cueback team-token`。保留 `token` 供管理员登录，并将 `token_sha256` 填入安装向导。应用中心选择「手动安装」，打开 `.fpk`，选择安装卷，填写管理员摘要。
2. 在「应用设置 → 授权目录」授权 `cueback_team` 实际需要读取的媒体、模型和证书。外置持久目录还需写权限。使用应用账户能访问的绝对路径，例如 `/vol1/团队媒体`。媒体库路径使用实际目录，应用会拒绝路径中的符号链接。挂载和 ACL 由 fnOS 管理。[官方应用权限](https://developer.fnnas.com/docs/core-concepts/privilege/)
3. 由 NAS 管理员在受限配置目录编辑 `server.json` 和 `team.json`。文件写完后，在应用设置提交「检查当前配置」，然后在应用中心停止、启动。用浏览器或 CueBack 团队客户端打开配置的站点地址，输入 `token`。首次由全库管理员在工作台添加 `roots` 下的目录。

也可在设备端使用官方 `appcenter-cli install-fpk cueback-team-x86_64.fpk --env config.env`。环境文件只需一行 `wizard_admin_sha256=<管理员摘要>`，手动安装的信任提示以应用中心界面为准。[官方测试流程](https://developer.fnnas.com/docs/quick-started/test-application/)

应用 ID 是 `cueback-team`。应用中心提供启动、停止与状态。以下路径是 fnOS 应用目录下稳定的入口，系统会指向所选卷。[官方应用框架](https://developer.fnnas.com/docs/core-concepts/framework/)

| 路径 | 用途 |
| --- | --- |
| `/var/apps/cueback-team/target` | 已安装的应用与运行时 |
| `/var/apps/cueback-team/etc/server.json` | 监听、访问地址、模型、TLS、持久目录 |
| `/var/apps/cueback-team/etc/team.json` | 媒体根目录、成员令牌摘要与访问范围 |
| `/var/apps/cueback-team/var/data` | 默认 SQLite、索引、收藏、工作台成员授权及预览缓存 |
| `/var/apps/cueback-team/var/control/service.log` | 当前运行日志，上一次启动记录为 `service.previous.log` |

配置文件初始权限为 `0600`。修改配置时保持 `cueback_team` 可读，原子替换 `team.json`。应用在每次请求读取团队权限，令牌撤销和库级授权立即影响后续请求。网络、TLS、模型及数据设置在启动时读取。使用普通本地文件系统保存 SQLite，并在移动或备份持久目录前停止服务。卸载前备份 `etc` 和默认 `var/data`，也可选用已授权的外置持久目录保存数据。包脚本保留外置文件。

### 媒体路径与成员访问

在 `team.json` 中给出媒体根目录。`token_sha256` 用各成员由 `team-token` 生成的实际摘要替换。`libraries` 为工作台中登记的库 ID，`["*"]` 用于全库管理员。团队成员的库级授权由 CueBack 执行，所有媒体读取都使用 fnOS 包用户的文件权限。[团队权限模型](team.md)

```json
{
  "roots": ["/vol1/团队媒体", "/vol2/授权归档"],
  "users": [
    {"name": "admin", "token_sha256": "<管理员摘要>", "libraries": ["*"], "manage": true},
    {"name": "editor", "token_sha256": "<剪辑成员摘要>", "libraries": [], "workspace_grants": true, "manage": false}
  ]
}
```

### HTTPS 反向代理

默认只监听 `127.0.0.1:8312`。在同一台 NAS 上运行具备可信证书的 HTTPS 反代，转发站点根路径至 `http://127.0.0.1:8312`，传递原始 HTTP `Host`（含非默认端口时保留端口），并填写客户端使用的 HTTPS 地址。浏览器和团队客户端统一使用该地址。

```json
{
  "host": "127.0.0.1",
  "port": 8312,
  "public_url": "https://cueback.example.net",
  "model": "/vol1/模型/embeddinggemma-2-740m.litertlm",
  "data_dir": "/vol1/应用持久数据/CueBack"
}
```

`model` 指向可读取的 `.litertlm` 文件。`data_dir` 指向已存在、包用户可写、与媒体根目录分开的目录。`model` 或 `data_dir` 可各自留空，分别采用无模型模式和默认 `var/data`。

### 直接 HTTPS 或局域网测试

直接 HTTPS 将 `host` 设为 NAS 网卡 IP 或 `0.0.0.0`，将 `public_url` 设为对应证书和端口的地址，例如 `https://cueback.example.net:8312`。额外设置绝对路径 `tls_cert`（PEM 证书链）与 `tls_key`（PEM 私钥，包用户可读，无口令）。端口可设为 1024–65535，绑定冲突会由启动脚本报出。服务通过 URL 的主机与端口检查 `Host`，客户端应统一使用配置的站点地址。

仅在可信局域网临时测试明文 HTTP 时，将 `host` 设为实际网卡 IP 或 `0.0.0.0`、`public_url` 设为客户端使用的 `http://` 地址、显式加上 `"allow_insecure_lan": true`。明文连接会传输令牌。应用中心管理服务，Web 工作台通过上述地址打开。

## 从当前源码构建

构建机为 Linux x86_64，需 Python 3.11+、`curl`、`tar`、`xz`。在 Debian 12 构建需 `gcc`、`make`、`pkg-config`、`dpkg-deb`。脚本先验证锁定依赖的 SHA-256，再从当前工作区复制 CueBack 服务源码和 Web 资源，编译 FFmpeg/FFprobe，并调用官方 `fnpack build`。Python 发布包与 LiteRT wheel 在构建时解开，运行时无需 pip 操作。FFmpeg 仅提供本地媒体处理，网络协议、采集设备和依赖外部库的可选组件已关掉，libx264 随包静态链接。[依赖锁](../deploy/fnos/sources.json) · [官方 fnpack](https://developer.fnnas.com/docs/cli/fnpack/)

```sh
python3 scripts/build-fnos.py
```

在其他 Linux x86_64 主机上可以用已安装上述编译工具的 Debian 12 镜像来编译媒体工具。打包仍调用宿主上的官方 fnpack，运行时也直接由 fnOS 启动。此处用 `buildpack-deps:bookworm` 举例，复现时可填写自己的已固定镜像摘要。

```sh
python3 scripts/build-fnos.py --media-builder-image buildpack-deps:bookworm
```

`--offline` 使用 `artifacts/fnos/cache/` 中经校验的输入及本地编译镜像。默认使用 `--nosign` 生成调试包。正式构建时传入 `--sign` 使用 fnpack 中导入的证书，或传入 `--key /safe/developer.key --cert /safe/developer.crt`。输出包括 `.fpk`、`SHA256SUMS`、`PAYLOAD-SHA256SUMS` 和 `media-sources/` 中对应的 FFmpeg/x264 源码及编译脚本。发布二进制时应同时提供其对应源码。fnpack 会写入生成的应用归档元数据，依赖与 CueBack 内容可复核，外层包摘要不承诺跨次相同。[FFmpeg GPL 说明](https://ffmpeg.org/legal.html)

## 本地冒烟

以下命令解开正式构建产物，使用 Debian 12 容器模拟 fnOS 的私有目录与生命周期变量。容器关闭外部网络，应用文件、权重和媒体以只读方式挂载。把 `--model` 指向已有权重，可复验真实推理、中文检索、预览与 Range。省略该参数可复验基础服务。

```sh
python3 -B deploy/fnos/smoke.py \
  --model /path/to/embeddinggemma-2-740m.litertlm
```

实际成品为 85,137,544 字节，SHA-256 为 `7028ada432df49c649bf0c919004c79fa2a7f6b8c4c440ab195d352744ec2e59`。Debian 12 容器以 UID 1000 通过安装回调与重试、配置检查、启动与停止状态、端口占用、LAN、HTTPS、令牌与库级权限、预览和源片 Range、续播及外置目录重启恢复。外置 740M 权重模式通过真实模型加载及中文语义检索。解包对照了 CueBack 源文件哈希，权重文件数量为 0。[总校验和](../artifacts/fnos/SHA256SUMS) · [权重模式记录](../artifacts/fnos/smoke.log) · [无权重模式记录](../artifacts/fnos/smoke-no-model.log)

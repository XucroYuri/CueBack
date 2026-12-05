# CueBack 团队服务 Docker 部署

CueBack 团队服务使用本地片源和外置的 EmbeddingGemma 2 740M 权重。发布镜像、权重和部署模板可提前带到目标机，配置、启动、建库、检索和播放均可离线。镜像已验证的平台为 Linux `amd64`。[模型权重与校验](model.md)

## 在新局域网首次配置

在存放媒体和权重、运行 Docker 引擎的机器上执行。需要 Python 3、Docker Compose v2，以及与发布包同版、支持密码账号的本地 CueBack 团队服务镜像。先确定宿主机绑定 IP、空闲端口和同事在浏览器中实际使用的网址。管理员可给容器指定有相应媒体读取权限的数值 UID/GID，两者皆须非零。普通 Linux 用户执行助手时，默认沿用该用户的 UID/GID。以 root 执行时，零值默认切换到 `10001`。Docker 的 rootless 或用户命名空间须按映射后的宿主机身份开放媒体和权重的访问权限。

在发布包目录中运行以下命令，按提示填写路径和首位管理员的用户名（默认 `admin`）。最后在终端隐藏输入并确认初始密码。密码至少 8 个字符，UTF-8 编码至多 1024 字节。直接按回车可让助手生成密码。首次部署只需要一个管理员，普通成员由管理员登录网页后创建。[首次配置助手](../deploy/docker/lan_setup.py)

```sh
python3 -B lan_setup.py
```

自动化调用可用 `--non-interactive`，助手默认生成初始密码。自动化已有初始密码时，追加 `--admin-password-stdin < /path/to/private-password-file`，从私有文件或管道读取一行。以下以已经导入的 `cueback-team-server:release-tag` 为例，替换为包中发布的 tag、本机地址和实际路径。`--media-probe` 可指定媒体根下一个已知非空的文件，用于检查挂载内容及打开权限。`--output-dir` 必须是新路径，`--data-dir` 可以是新路径或专用空目录，这两个路径的上级目录须已存在。

```sh
python3 -B lan_setup.py --non-interactive \
  --image cueback-team-server:release-tag \
  --output-dir /srv/cueback/instance --data-dir /srv/cueback/state \
  --media-dir /srv/team-media --media-probe '试看片/测试素材.mp4' \
  --model-file /srv/models/embeddinggemma-2-740m.litertlm \
  --bind-ip 192.168.20.15 --port 8312 --public-url http://192.168.20.15:8312 \
  --uid 10001 --gid 10001 --admin-name 管理员
```

HTTPS 反代入口使用 `--bind-ip 127.0.0.1 --public-url https://cueback.example.org`，把代理上游指向 Docker 主机的发布端口。输入网址应使用站点根路径，端口若为协议默认值会规范化。直连 HTTP 只在可信局域网使用，客户端实际访问的主机名和端口须与公开网址一致。回环绑定时，`http://127.0.0.1:端口/` 适用于本机验收。配置助手仅绑定回环或本机私有网卡地址。通过域名访问时，使用客户端信任的 HTTPS 入口。请在未设置其他项目的 `COMPOSE_FILE`、`COMPOSE_PROJECT_NAME` 等覆盖项的终端中运行。[HTTPS 反向代理](#https-反向代理)

助手分配独立 Compose 项目名，检查端口和已有容器的挂载，拒绝覆盖部署目录或采用已有业务数据。容器预检使用配置中的非 root 用户、相同的媒体、权重、认证和数据挂载，并在禁网临时容器里实际加载模型。它查看媒体根的一层目录入口，并按需打开指定探针文件，用临时数据库检查数据挂载支持 SQLite WAL 和写入读回。预检过程中不会登记或扫描片库。修复路径、ACL 或模型文件后，用相同命令重试即可。启动时会重新核对数据的实例标记和媒体探针。将 SQLite 数据放在目标机的本地持久文件系统，媒体可来自已挂载的 NAS，共享目录可用探针防止掉线后误接入空目录。

预检通过后按照助手输出进入部署目录并启动。Compose 使用本地镜像，`up` 会等待服务自身的健康检查。启动后可再单独检查宿主机挂载。

```sh
cd /srv/cueback/instance
docker compose up -d --wait --wait-timeout 120
docker compose ps
docker compose run --rm --no-deps -T preflight
```

管理员从部署目录的 `credentials/admin.json` 读取 `url`、`name` 和 `password`，打开浏览器并用用户名和初始密码登录。助手只在创建实例时保存这份 `0600` 私有文件，终端显示文件路径。初始密码经标准输入交给禁网临时容器内的 `cueback.accounts.hash_password`。服务只读挂载 `/etc/cueback`，其中的 `team.json` 保存密码哈希。持久目录的 `storage/` 由容器用户创建并以 `0700` 保存。

管理员登录网页后在「管理成员」选择「创建成员」，将临时密码通过安全渠道交给本人，再用片库的「成员访问」分配授权。网页创建的账号和片库授权随持久数据保存。[团队权限说明](team.md)

需要兼容旧客户端或保留恢复凭据时，可在首次配置加 `--admin-recovery-token`。同一管理员可用密码登录，也可在登录页选择「使用旧访问令牌」，输入该文件中的 `token`。旧脚本显式传入 `--member-name` 时会额外生成 `credentials/member.json`（`0600`），并保留管理员令牌，原有 `name`、`token` 和 `url` 字段继续可用。

## 独立查询模型

默认用单个模型实例索引和查询。服务器有足够的内存余量时，可在生成的 `compose.yaml` 的 `server` 服务 `command` 列表末尾追加 `--separate-query-model`，然后运行 `docker compose up -d --wait`。容器读取同一份外置权重并建立独立的查询实例。可从工作台「连接信息」核对，移除选项并重启即可恢复单实例。[查询调度与内存实测](dual-query-model.md)

## 准备离线发布包

在发布机使用实际发布 tag。将以下三个文件放入同一目录，再写入一行本地镜像的 tag 作为交互默认值，并导出同一镜像。HTTPS 代理示例可按需一起分发。完整权重作为经校验的外置文件交付，模型文件可放在包旁边。部署资料中只放通用模板与镜像，不放现场生成的实例目录、数据和登录材料。[Compose 模板](../deploy/docker/compose.lan.yaml.in) · [预检脚本](../deploy/docker/lan_preflight.py) · [模型校验](model.md)

```sh
image='cueback-team-server:release-tag'
bundle='./cueback-docker-release'
mkdir -p "$bundle"
install -m 0644 deploy/docker/lan_setup.py deploy/docker/lan_preflight.py \
  deploy/docker/compose.lan.yaml.in deploy/docker/nginx.conf.example "$bundle/"
printf '%s\n' "$image" > "$bundle/image-tag.txt"
docker image save --output "$bundle/cueback-team-server.tar" "$image"
```

目标机可用 `docker image load --input cueback-team-server.tar` 导入，再从包内运行助手。若管理员已经导入该发布镜像，可直接传 `--image` 选定已存在的 tag。带模型的安装和启动过程不需要 Docker 仓库、Python 包索引或 CueBack 源码仓库。

## 独立验收和迁移

本机从源码目录运行验收，指定包含账号功能的本地镜像与外置权重。脚本复制离线包模板到临时目录，使用独立回环端口和临时数据，验证隐藏输入、管理员首次密码登录、网页创建成员后的密码登录、管理员恢复令牌和旧成员令牌，以及故障重试、已有数据保护、实际挂载和真实模型加载。脚本结束时清理各测试项目。[Docker 首次配置验收](../tests/docker_lan_setup_smoke.py)

```sh
python3 -B tests/docker_lan_setup_smoke.py \
  --image cueback-team-server:release-tag --model /path/to/embeddinggemma-2-740m.litertlm
```

如将验收脚本一并放进离线包，在目标机可运行 `python3 -B docker_lan_setup_smoke.py --setup-dir . --image 实际发布tag --model 权重路径`。可加 `--uid` 和 `--gid` 检查现场的非 root 身份。

在有 Docker 的 NAS 或 Linux 主机上单独验收时，导入相同镜像，将部署和数据放到独立的新路径，选一个未用端口和单独的少量样片目录，先执行助手和预检，再从第二台局域网设备打开输出的网址。依次验证管理员用初始密码登录、登记并索引少量样片、从网页创建并授权普通成员，以及普通成员登录检索和播放。最后在该部署目录执行 `docker compose down`，宿主持久目录会保留。完成现场验证后用正式的新部署路径和权限独立配置。

迁移同一实例时，先停止源实例并备份部署目录及整个持久目录，包括 `storage/.cueback-instance`。在目标主机上恢复时保留实例名、认证摘要、数据权限和容器内挂载目标，按目标机器调整生成的 Compose 中的宿主路径、绑定 IP、端口与公开网址。再次运行预检，再启动目标实例，同步把新网址通知同事。若媒体文件系统设备或 inode 身份改变，旧索引和库级授权可能判为离线。对已更换的素材目录，应使用新的容器内目录路径登记、重新索引和授权，已有索引的迁移结果以现场验证为准。[片库根目录身份与授权](team.md)

## 从源码构建与维护手工 Compose 实例

这一节沿用开发镜像 `cueback-team-server:dev` 和手工示例。镜像使用 Python 3.12、LiteRT-LM 0.20.0 和 Debian FFmpeg / ffprobe 7.1.5，以 CPU 运行模型。镜像首次构建需要访问基础镜像仓库、Debian 签名快照和 PyPI，也可复用本机 Docker 构建缓存。[镜像构建](../Dockerfile)

从仓库根目录运行。基础镜像用摘要锁定，FFmpeg 及其依赖来自两个固定时间的 Debian 快照，LiteRT-LM wheel 由 SHA-256 锁定。升级时在同一次变更中复跑文末验收。构建上下文只包含服务源码、网页资源和依赖锁，模型、媒体、运行数据与认证配置均从容器外提供。[构建上下文](../.dockerignore) · [依赖锁](../deploy/docker/requirements.lock)

```sh
docker build --platform linux/amd64 -t cueback-team-server:dev .
```

如果基础镜像仓库不可达，可增加 `--build-arg PYTHON_REPOSITORY=docker.m.daocloud.io/library/python`，继续使用同一个摘要。如果本机 Docker 网桥无法访问依赖源，Linux 上可增加 `--network host`。本次在没有 Buildx 插件的主机上，使用 `DOCKER_BUILDKIT=0` 完成构建。

准备宿主机片库目录和已校验的 `.litertlm` 文件。以下命令将管理员的令牌和摘要直接写入私有文件，只把摘要输出到终端。通过安全渠道将私有文件交给管理员本人。[认证模板](../deploy/docker/team.example.json)

```sh
install -d -m 0700 "$HOME/.config/cueback"
login_file="$HOME/.config/cueback/admin-login.json"
(
  umask 0077
  set -C
  docker run --rm --network none --pull never --log-driver=none cueback-team-server:dev team-token > "$login_file"
)
python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["token_sha256"])' "$login_file"
```

将认证目录与环境文件放在仓库外，编辑 `team.json.next`，用 `token_sha256` 摘要替换模板占位符。

```sh
config_dir="$HOME/.config/cueback/auth"
cueback_env="$HOME/.config/cueback/docker.env"
install -d -m 0700 "$HOME/.config/cueback"
sudo install -d -m 0750 -o "$(id -u)" -g 10001 "$config_dir"
install -m 0600 deploy/docker/team.example.json "$config_dir/team.json.next"
${EDITOR:-vi} "$config_dir/team.json.next"
sudo chgrp 10001 "$config_dir/team.json.next"
chmod 0640 "$config_dir/team.json.next"
mv -f -- "$config_dir/team.json.next" "$config_dir/team.json"
install -m 0600 deploy/docker/.env.example "$cueback_env"
${EDITOR:-vi} "$cueback_env"
```

将 `CUEBACK_CONFIG_DIR`、`CUEBACK_MEDIA_DIR`、`CUEBACK_MODEL_FILE` 改为对应的宿主机绝对路径。进程以容器 UID / GID `10001:10001` 运行，需要读模型文件、遍历并读取片库。若 Docker 使用 rootless 或用户命名空间，请按宿主机映射后的 UID / GID 配置读权限。[环境变量模板](../deploy/docker/.env.example)

| 用途 | 容器路径 | 挂载 |
| --- | --- | --- |
| 影片和字幕 | `/media` | 宿主机目录，只读 |
| EmbeddingGemma 2 | `/models/embeddinggemma-2-740m.litertlm` | 宿主机权重文件，只读 |
| 团队配置 | `/etc/cueback/team.json` | 挂载上级认证目录，只读 |
| SQLite 索引、向量、收藏和预览缓存 | `/var/lib/cueback` | 命名卷 `cueback-team_data`，可写 |

```sh
cueback_compose() {
  docker compose --env-file "$cueback_env" -f deploy/docker/compose.yaml "$@"
}
cueback_compose config --quiet
cueback_compose up -d --wait
cueback_compose ps
```

浏览器和 CueBack Team 客户端默认连接 `http://127.0.0.1:8312`。管理员登录后添加 `/media` 或其子目录，等待片库状态变为就绪。用容器内绝对路径注册片库，迁移时保持注册路径和宿主源目录的文件身份一致。成员的 `libraries` 填具体库 ID，`["*"]` 加 `"manage": true` 可登记新目录，`roots` 控制可授权的容器内媒体根目录。[Compose 配置](../deploy/docker/compose.yaml) · [团队权限说明](team.md) · [团队客户端](desktop-team.md)

## 更新权限和维护数据

需要由工作台管理片库访问的成员，在其账号配置上设置 `"workspace_grants": true`。全库管理员登录后从该片库的「成员访问」勾选或移除成员。配置中的 `libraries` 是固定授权。工作台授权保存在数据卷，认证目录可继续只读挂载。

新成员可从团队网页创建并由管理员分配片库。手工维护旧配置型账号时，可沿用上节的私有文件生成令牌方式。更新配置型账号或固定授权时在宿主认证目录准备完整 JSON，检查摘要和片库 ID，设置原有权限，再把临时文件原子替换成 `team.json`。服务重新读取配置，删除令牌摘要后，此令牌对应的后续请求和现有会话即失效。保留用户的 `name` 可以沿用该用户的收藏。浏览器用同源登录 Cookie，API 客户端可在 `Authorization` 请求头发送 `Bearer <token>`。[认证实现](../cueback/access.py)

在助手生成的实例目录中使用 `docker compose`，手工 Compose 实例使用前文的 `cueback_compose`。每份持久数据只运行一个服务实例。普通 `down` 保留宿主数据目录或镜像示例的命名卷。备份前等索引完成并执行 `stop`，保存 SQLite 文件、预览缓存和宿主认证配置。更新 FFmpeg、模型或模型运行时后，执行 `up -d --force-recreate --wait` 并重新扫描相关片库。运行中的权重文件保持不变。故障时用 `logs --tail=80 server` 查看模型初始化、授权配置和索引错误。[模型指纹约定](model.md#编码约定)

## 可信局域网 HTTP

将环境文件中的发布 IP 改为 Docker 主机的私网 IP，把 `CUEBACK_PUBLIC_URL` 改为客户端实际输入的同一地址及端口，再运行 `cueback_compose up -d --wait`。在网络策略中将发布端口限制在测试客户端网段。局域网 HTTP 会明文传输测试凭证和媒体。

```dotenv
CUEBACK_BIND_IP=192.168.1.20
CUEBACK_HOST_PORT=8312
CUEBACK_PUBLIC_URL=http://192.168.1.20:8312
```

## HTTPS 反向代理

让宿主机反代终止 TLS，CueBack 的 Docker 端口继续只发布到宿主机 `127.0.0.1`。公网场景使用 Docker Engine 28.0 或更新版本的回环发布语义，并由防火墙对所需客户端只开放代理 HTTPS 端口。证书的域名应与入口一致，并受客户端信任。下面的示例在宿主机运行 Nginx，将请求转发到 `127.0.0.1:8312`。[Docker 端口发布](https://docs.docker.com/engine/network/port-publishing/) · [Nginx 配置示例](../deploy/docker/nginx.conf.example)

```dotenv
CUEBACK_BIND_IP=127.0.0.1
CUEBACK_HOST_PORT=8312
CUEBACK_PUBLIC_URL=https://cueback.example.org
```

容器内 `--host 0.0.0.0` 接受来自 Docker 网桥的流量。当前 CLI 对容器内的非回环 HTTP 监听仍要求 `--allow-insecure-lan`，所以 Compose 在反代模式也显式传入此选项。`--public-url` 使用外部 HTTPS 来源，登录 Cookie 才会带 `Secure`。公网入口由宿主机上的代理提供。如采用 CueBack 内置 TLS，CLI 要求 `--cert` 和 `--key` 同时指定，并提供匹配的 HTTPS `--public-url`。[启动参数](../cueback/__main__.py) · [Host、Origin 和 Cookie 检查](../cueback/server.py)

`CUEBACK_PUBLIC_URL` 填完整来源，站点部署在路径 `/`。默认端口使用浏览器实际发送的形式，例如 `https://cueback.example.org`。使用非默认端口时填写 `https://cueback.example.org:8443`。代理用 `proxy_set_header Host $http_host` 保留原始 Host 和端口，原样转发浏览器的 Origin、Cookie 与 Range。保持缓存关闭和续播响应流式传输。示例对请求体和同一客户端连接数设上限。代理日志应避开授权头和 Cookie。[Nginx 代理指令](https://nginx.org/en/docs/http/ngx_http_proxy_module.html)

## 本地验收

下列脚本需要宿主机安装 Docker Compose、Python 3、FFmpeg 和 ffprobe，并指定已存在的权重。第二项还需要 curl、OpenSSL 和本地镜像 `nginx:1.28.3-alpine3.23`。脚本使用独立 Compose 项目和本机回环端口，默认清理测试容器与数据卷。[模型与播放验收](../tests/docker_smoke.py) · [HTTPS 验收](../tests/docker_proxy_smoke.py)

```sh
model="${XDG_CACHE_HOME:-$HOME/.cache}/cueback-embeddinggemma2/embeddinggemma-2-740m.litertlm"
python3 -B tests/docker_smoke.py --model "$model"
python3 -B tests/docker_proxy_smoke.py --model "$model"
```

真实模型容器扫描原创《站台微光》片段与一段带音频的蓝色对照。两段均无字幕。中文亲吻场景查询中，分镜相似度约为 0.705，蓝色对照约为 0.598。「纯蓝色画面」查询将蓝色对照排在首位。检查覆盖解码 H.264/AAC 预览和 fMP4 续播、源片与预览的 `206` 响应、在线撤权，以及重建容器后索引、向量和收藏仍可读取。HTTPS 验收使用本地临时证书，验证非默认端口的 Host 转发、同源登录和 `Secure` Cookie。附上 `--port 8312 --keep` 可保留测试实例供客户端联调，并将临时令牌保存到仅宿主操作者可读的文件。

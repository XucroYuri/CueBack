# CueBack 团队服务 Docker 部署

镜像为 `cueback-team-server:dev`，当前验证平台为 Linux `amd64`。服务使用 Python 3.12、LiteRT-LM 0.20.0 和 Debian FFmpeg / ffprobe 7.1.5，以 CPU 运行 EmbeddingGemma 2 740M。镜像首次构建需要访问基础镜像仓库、Debian 签名快照和 PyPI，也可复用本机 Docker 构建缓存。启动、建库、检索和播放使用本地权重与片源。[模型权重与校验](model.md) · [镜像构建](../Dockerfile)

## 构建与启动

从仓库根目录运行。基础镜像用摘要锁定，FFmpeg 及其依赖来自两个固定时间的 Debian 快照，LiteRT-LM wheel 由 SHA-256 锁定。升级时在同一次变更中复跑文末验收。构建上下文只包含服务源码、网页资源和依赖锁，模型、媒体、运行数据与认证配置均从容器外提供。[构建上下文](../.dockerignore) · [依赖锁](../deploy/docker/requirements.lock)

```sh
docker build --platform linux/amd64 -t cueback-team-server:dev .
```

如果基础镜像仓库不可达，可增加 `--build-arg PYTHON_REPOSITORY=docker.m.daocloud.io/library/python`，继续使用同一个摘要。如果本机 Docker 网桥无法访问依赖源，Linux 上可增加 `--network host`。本次在没有 Buildx 插件的主机上，使用 `DOCKER_BUILDKIT=0` 完成构建。

准备宿主机片库目录和已校验的 `.litertlm` 文件。用下面的命令生成首位管理员的令牌和摘要。将令牌交给管理员本人，通过受限配置文件保存摘要。[认证模板](../deploy/docker/team.example.json)

```sh
docker run --rm --network none --pull never cueback-team-server:dev team-token
```

将认证目录与环境文件放在仓库外，编辑 `team.json.next`，用命令输出的 `token_sha256` 替换模板占位符。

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

每位成员用 `team-token` 单独生成令牌。更新账号或固定授权时在宿主认证目录准备完整 JSON，检查摘要和片库 ID，设置原有权限，再把临时文件原子替换成 `team.json`。服务重新读取配置，删除令牌摘要后，此令牌对应的后续请求和现有会话即失效。保留用户的 `name` 可以沿用该用户的收藏。浏览器用同源登录 Cookie，API 客户端可在 `Authorization` 请求头发送 `Bearer <token>`。[认证实现](../cueback/access.py)

普通 `cueback_compose down` 保留命名卷。数据目录只运行一份服务实例。备份前等索引完成并执行 `cueback_compose stop`，按卷备份 SQLite 文件及预览缓存，认证配置在宿主机另行备份。更新 FFmpeg、模型或模型运行时后，用 `cueback_compose up -d --force-recreate --wait` 重新挂载和加载，随后重新扫描相关片库。运行中的权重文件保持不变。故障时用 `cueback_compose logs --tail=80 server` 查看模型初始化、授权配置和索引错误。[模型指纹约定](model.md#编码约定)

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

# 团队服务：受控试运行

个人版默认只绑定本机。以下是早期团队服务，可在一台 Windows、macOS 或 Linux 主机上提供目录索引、预览和访问授权，客户端连接该服务的 HTTPS 地址。它采用 **CueBack 管理的库级权限**，目前尚未对接 NAS 文件 ACL、用户组或对象存储服务，不能将服务账号的文件访问权当成团队成员自己的 NAS 权限。需要细到文件的团队应先完成 NAS ACL 适配和验收。当前 Windows 助手的预览、缩略图及续播暂不可用，需先完成 Windows 文件句柄绑定的实现和竞态测试。

## 配置

先运行 `python -m cueback team-token`，每个成员各生成一个令牌。令牌只通过安全渠道发给本人；配置文件仅保存 `token_sha256` 摘要。下面用占位摘要展示结构，`libraries` 必须使用已登记的具体库 ID，`*` 只用于需要访问所有库的管理员。`roots` 必须是服务所在机器的允许根路径。

```json
{
  "roots": ["/srv/team-media"],
  "users": [
    {"name": "admin", "token_sha256": "64位小写十六进制摘要", "libraries": ["*"], "manage": true},
    {"name": "writer", "token_sha256": "另一个64位小写十六进制摘要", "libraries": ["替换为具体库ID"], "manage": false}
  ]
}
```

保存到应用数据目录之外的受限文件，例如 `team.json`。不要提交令牌和配置文件。团队服务启动：

```sh
python -m cueback serve --data-dir /srv/cueback --team-config /etc/cueback/team.json --host 127.0.0.1 --port 8312 --public-url https://cueback.example.com
```

将 HTTPS 反向代理的唯一入口转发到 `127.0.0.1:8312`，代理应原样传递外部 Host；应用验证 Host 和请求 Origin。使用内网私有域名和可信 TLS 证书，浏览器通过 HTTPS 登录令牌。也可直接传 `--cert` 和 `--key` 启用内置 TLS，并将 `--public-url` 指向该证书对应的 HTTPS 地址。测试时只有显式指定 `--allow-insecure-lan` 才可在非回环地址启用 HTTP；测试凭证可能被同网段设备截获。

在新服务上先用 `libraries: ["*"]` 的管理员登录并添加服务器绝对目录，查看库 ID 后填入各成员的 `libraries`。新用户或 ACL 修改写入配置文件后，服务在每个请求重新读取权限；旧会话在令牌删除后无效。正在传输中的 HTTP 响应或已被客户端接收的媒体不会被撤回。服务异常中断时在客户端重连即可；本版暂无生产级单点登录、访问审计和备份恢复，公网生产使用前须补齐。

所有搜索结果、缩略图、每次预览与媒体 Range 请求均鉴权，敏感响应设置 `Cache-Control: private, no-store`。源片只经授权的素材 ID 访问，客户端不得传任意服务端文件路径。`manage` 账号能增加 `roots` 下的目录。反向代理应限制请求体与并发，维护 TLS 和可访问日志中的敏感数据策略。避免把一人使用的 token 放在 URL 里。

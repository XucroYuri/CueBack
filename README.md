# CueBack 闪回

CueBack 是面向影视和动画创作者的本地影视库、片段检索与播放器。个人版在本机读取选择的目录。团队版可以把目录、模型与索引放在局域网服务器，客户端用同一工作台检索、预览和续看。

开发中的功能与限制见 [开发记录](docs/开发记录.md)、[开发里程碑](docs/里程碑.md)、[原始开发方案](CueBack-开发方案.md)和[视觉对标](CueBack-视觉对标.html)。请使用测试素材和独立数据目录试运行，暂不要把其当作生产数据唯一副本。

## 环境

- Python 3.10 或更新版本。
- FFmpeg 与 ffprobe 位于 PATH。生成预览需要含 libx264 和 AAC 编码器的 FFmpeg。
- 启用多模态搜索需另行准备 EmbeddingGemma 2 的本地模型和运行时，模型下载与具体步骤见 [模型运行说明](docs/model.md)。不启用模型时仍可浏览及查找片名和字幕，不能将此称作视觉语义检索。

## 个人版试运行

Linux x64、Windows x64、Apple Silicon 和 Intel Mac 有开发安装包。打开桌面启动器，选片库目录。要启用多模态检索，在「本地模型」中绑定权重并重新扫描片库。[桌面使用说明](docs/desktop.md) · [安装包与验证记录](docs/开发记录.md#个人版测试安装包)

也可以在项目目录运行个人助手。

```sh
python -m cueback serve --open
```

助手默认只在 `127.0.0.1` 监听随机端口，首行输出单次有效的启动地址。用该地址打开页面，添加本机文件夹。`--data-dir` 可指定索引和代理缓存目录。已有模型时加 `--model /绝对路径/模型文件`，实际支持的路径类型见模型说明。`Ctrl+C` 停止服务。影视原片始终保留在原路径。

## 团队模式

在新的局域网部署时，由管理员选择本站的网址、媒体目录和外置权重。登录工作台后可从「连接信息」取得本次部署的网址与 Agent CLI 登录命令。[局域网试点与验收](docs/局域网试点.md)

NAS 负责加载 EmbeddingGemma 2、建立共享片库的索引和生成片段预览。飞牛管理员可安装原生 FPK；通用 Linux 服务器可部署 Docker Compose。将素材与权重只读挂载，目录索引、预览缓存和访问配置放在独立的持久目录。[fnOS 应用](docs/fnos.md) · [Docker 部署](docs/docker.md)

全库管理员可以从工作台添加片库，并在「成员访问」中分配给已启用工作台授权的成员。制作人员在 CueBack Team 或浏览器打开服务地址，输入剧情描述即可比较、播放候选片段。桌面 Agent 通过 `cueback libraries`、`cueback search` 和 `cueback clip` 访问同一服务和片库授权，`cueback skill show` 可查看内置使用说明。可信局域网可显式使用内网 IP 的 HTTP，公网入口使用 HTTPS。[首次连接与手动添加片库](docs/团队首次使用.md) · [团队授权](docs/team.md) · [桌面客户端](docs/desktop-team.md) · [CLI 与 Skill](docs/client-cli.md)

网页和桌面端支持团队用户名与密码。管理员可以在「管理成员」开通账号，片库按成员授权。Agent 用户可从自己的账号页创建专用访问密钥。[账号使用](docs/团队账号.md)

试用反馈请附版本和最少复现步骤。参与迭代时从主线创建个人分支，以独立 PR 提交。[参与开发](CONTRIBUTING.md)

## 验证

```sh
python -m unittest discover -s tests -v
```

测试会生成临时视频，需本机 FFmpeg。验证浏览器工作台的片库导入、搜索、出点暂停与续播，可另运行 `node tests/ui_workbench.mjs`，需要 Google Chrome。模型推理和三大桌面的签名安装包另行验证。

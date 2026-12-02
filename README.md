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

团队管理员在能访问素材目录的机器上运行服务，再分配库权限。创作者可使用浏览器、个人版中的团队窗口，或独立的 CueBack Team 客户端。服务端默认精确检索，也可试用 USearch 候选索引。[团队服务](docs/team.md) · [团队客户端](docs/desktop-team.md) · [索引对照结果](docs/vector-index.md)

## 验证

```sh
python -m unittest discover -s tests -v
```

测试会生成临时视频，需本机 FFmpeg。验证浏览器工作台的片库导入、搜索、出点暂停与续播，可另运行 `node tests/ui_workbench.mjs`，需要 Google Chrome。模型推理和三大桌面的签名安装包另行验证。

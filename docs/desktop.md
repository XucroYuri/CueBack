# CueBack 桌面端

启动器可以打开本机个人媒体库，也可以连接团队媒体库。个人库与团队库各开一个窗口，可以同时使用。关闭个人窗口会停止本机助手。关闭启动器会退出整个桌面应用。

Windows 本地助手通过已打开的源文件句柄生成预览、缩略图和续播，不会按路径重新打开素材。FFmpeg 从继承的 `fd:` 输入精确 seek，路径在打开后被替换也不会串片。续播直接流式转码，不把整片源文件复制到磁盘；预览缓存总量限制为 2 GiB，临时文件在失败或退出时回收。

## 使用个人媒体库

1. 在启动器点「打开个人媒体库」。桌面会启动随安装包分发的助手，并在系统 WebView 中打开一次性启动链接。
2. 点「添加片库」，在系统目录选择器选影视文件夹。确认路径后开始扫描。
3. `7e9cad1` 及以后版本可在候选中点「调整入出点」，以原片绝对时间缩短或延长到需要的画面，保存后试听并收藏。从左侧「我的收藏」可重新打开。选择的版本或原片不可用时，会显示暂不可用的数量。较早的个人测试包不包含此功能。
4. 关闭个人窗口再打开时，目录和索引会从应用数据目录恢复，并建立新的本机会话。

使用语义检索时，在启动器的「本地模型」区域选择已下载并校验的 `.litertlm` 文件，再打开个人库。路径会保存在本机，下次启动继续使用。模型不存在时须重新选择或清除绑定。更换模型后重新扫描片库。Linux x64、Windows x64 和 Apple Silicon 的 CI 构建包含 LiteRT-LM 原生运行时。Intel Mac 构建提供片名／字幕检索、个人播放和团队连接，语义检索可以连接支持该模型的团队服务。权重的版本、校验和与离线导入步骤见[本地模型说明](model.md)。

| 系统 | 个人数据位置 |
| --- | --- |
| Linux | `$XDG_DATA_HOME/app.cueback.desktop`，默认在 `~/.local/share` 下 |
| macOS | `~/Library/Application Support/app.cueback.desktop` |
| Windows | `%LOCALAPPDATA%\app.cueback.desktop` |

## 连接团队媒体库

填写团队服务的入口，例如 `https://media.example.org`。在打开的团队窗口使用团队管理员提供的连接凭证登录。仅局域网测试可以填写回环或内网 IP 的 HTTP 地址。团队窗口使用独立的临时浏览数据，顶层页面留在填入地址的同一来源，关闭窗口后重新连接需要再次登录。

只需要连接团队服务时，可安装独立的 [CueBack Team 轻量客户端](desktop-team.md)。它不含本机助手、LiteRT、模型或 FFmpeg，个人版仍按本文其余步骤使用自己的数据目录和媒体工具。

## 安装媒体工具

个人模式需要 `ffmpeg` 和 `ffprobe`，并使用带 `libx264` 的 FFmpeg 生成 MP4 预览。团队窗口的预览由团队服务生成。

- Linux 用 `sudo apt install ./CueBack_*.deb` 安装构建产物。Debian 包声明了 `ffmpeg` 与 WebKitGTK 播放用的 GStreamer 插件依赖。
- macOS 用 `brew install ffmpeg` 安装媒体工具。应用可从 Finder 启动，并查找 `/opt/homebrew/bin` 和 `/usr/local/bin`。
- Windows 用 `winget install --exact --id Gyan.FFmpeg` 安装媒体工具。应用会查找 `PATH` 和 WinGet 的链接目录。NSIS 安装包带 Microsoft WebView2 离线安装程序。

自定义工具目录可通过 `CUEBACK_FFMPEG_DIR` 设置，值为包含这两个可执行文件的绝对目录。

## 从源码运行

安装 Rust 1.100.1、Python 3.12 和上面的媒体工具。Windows 使用 MSVC C++ 工具链和 WebView2，macOS 使用 Xcode command line tools。Debian 或 Ubuntu 的编译依赖可用以下命令安装。 [Tauri 平台准备](https://v2.tauri.app/start/prerequisites/)

```sh
sudo apt-get install build-essential file libwebkit2gtk-4.1-dev \
  libayatana-appindicator3-dev libssl-dev librsvg2-dev libxdo-dev ffmpeg
```

从仓库根目录运行以下命令。调试壳默认选择 `python3`，Windows 选择 `python`。可以把 `CUEBACK_PYTHON` 设为开发虚拟环境的 Python 路径。

```sh
cargo run --locked --manifest-path desktop/src-tauri/Cargo.toml --features custom-protocol
```

## 本机打包

在与目标架构匹配的系统中安装 Node.js 22 和平台构建依赖，然后从仓库根目录运行。`<bundle>` 分别使用 Linux 的 `deb`、macOS 的 `app,dmg` 或 Windows 的 `nsis`。

```sh
python -m pip install . PyInstaller==6.22.3
python scripts/package-sidecar.py
npm --prefix desktop ci
npm --prefix desktop run build -- --bundles <bundle> -- --locked
```

脚本用 PyInstaller 的 one-dir 格式携带 Python 运行库和 `cueback/web`。冻结测试从独立目录运行助手，检查未授权请求、一次性票据、Cookie、个人 API 和 Web 资源。安装包内的 `sidecar/` 必须保留整个目录，包括 `_internal/`。默认使用已安装的 FFmpeg。私有构建可用 `--ffmpeg-dir` 收集预先核验的同平台可移植工具，再分发时应按所用 FFmpeg 构建的许可证提供相应材料。

在有官方 wheel 的平台上，先运行 `python -m pip install --only-binary=:all: -r requirements-model.txt` 即可将语义运行时随助手分发。打包脚本会收集 `litert_lm` 原生库和版本元数据。加 `--smoke-model /path/to/model.litertlm` 可验证冻结助手实际加载模型并返回指纹，权重仍保存在用户指定位置。 [PyInstaller 命令行选项](https://pyinstaller.org/en/stable/usage.html)

GitHub Actions 原生构建 Linux x64、Windows x64、macOS ARM64 和 macOS Intel 安装包。Rust 使用指定工具链和 Cargo 锁文件，Tauri CLI 使用 npm 锁文件，PyInstaller 从 PyPI 按版本安装。Linux 从 APT 获取 FFmpeg，macOS 使用 Homebrew，Windows 下载固定版本的 Gyan 发行包并校验 SHA-256。Tauri 从其上游获取 NSIS 和 Microsoft WebView2 安装资源，Linux 打包时从 Tauri 项目获取并校验 GStreamer 插件。构建完成后从解包的 deb、生成的 `.app` 和静默安装的 NSIS 目录分别启动助手，复测资源和会话。工作流产物供验证，分发签名、公证和发布另行完成。

## 运行边界

- 受信启动器从应用内置资源加载，只能请求启动个人库或打开团队窗口。它启动 `cueback-service serve --host 127.0.0.1 --port 0 --data-dir <path>`，开发环境使用 `python3 -m cueback serve`。桌面校验 stdout 首行的 loopback 启动链接，并交给个人 WebView 进行导航，助手兑换票据后重定向至工作台。
- `choose_library` 只授权给当次个人窗口和助手分配的具体 loopback 来源。命令校验当前页面和子进程，调用系统目录选择器后返回绝对路径，取消时返回 `null`。前端用本机会话提交目录，团队窗口没有 Tauri 命令权限。
- 桌面用 Unix 进程组或 Windows Job Object 回收助手和它启动的媒体进程。冻结后的 Unix 助手还监听父进程管道 EOF，以便桌面意外终止时退出。
- Windows 媒体读取依赖 FFmpeg 的 `fd` 协议和可 seek 的文件句柄。当前 CI 使用的 Gyan FFmpeg 8.0.1 支持该协议；缺少协议时预览与续播会报错，不会退回不安全的路径读取。绑定保证文件对象身份不变，但不冻结其他进程的原地写入；Windows 实机发布前仍须跑路径替换、Range 和续播回归。

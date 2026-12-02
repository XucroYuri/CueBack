# CueBack 团队版轻量客户端

`CueBack Team` 是独立的 team-only 安装包，只提供本地启动器和用户选择的团队服务页面。它不是个人完整版，也不包含离线个人库、模型或媒体工具。个人版 `CueBack` 的启动、存储和打包行为保持不变。

## 版本边界

- 客户端把媒体索引、检索、语义模型、预览转码和团队授权交给服务端。安装包不携带 Python 助手、LiteRT、模型权重、FFmpeg/ffprobe 或 sidecar。
- 启动器只包含“连接团队媒体库”，没有个人库、模型选择和本机目录选择界面。
- 团队窗口保留与应用一致的深色工作台体验，但页面来自所选团队服务；应用图标继续复用个人版图标。
- 这是可安装的在线客户端，不是完整离线个人产品。Windows 首次完整交付依赖 WebView2 运行时，详见下文。

## 安装

| 系统 | 安装包 | 安装后入口 |
| --- | --- | --- |
| Linux | `CueBack Team_*.deb` | `/usr/bin/cueback-team`，DEB 包名为 `cue-back-team` |
| macOS | `CueBack Team_*.dmg` | `CueBack Team.app` |
| Windows | `CueBack Team_*.exe`（NSIS） | `CueBack Team` 应用和 `cueback-team.exe` |

Linux 通过系统 WebKitGTK 播放团队服务的 H.264/AAC。DEB 声明 `libwebkit2gtk-4.1-0`、`libgtk-3-0`、`gstreamer1.0-plugins-good` 和 `gstreamer1.0-libav`。在提供这些软件包的 Debian 或 Ubuntu 软件源中，用 `apt install ./安装包.deb` 安装会一并解析系统依赖。`gstreamer1.0-libav` 通过系统共享库解码。FFmpeg 和 ffprobe 可执行文件及服务运行时由团队服务器提供。macOS 使用系统 WKWebView。

Windows NSIS 安装器使用 `embedBootstrapper`。已有 evergreen WebView2 的机器直接使用系统运行时。首次安装时如果缺少 WebView2，内嵌引导程序需要访问微软下载服务。归档的 Windows x64 个人版安装器中，WebView2 离线安装组件的解包体积为 294,302,984 字节（280.67 MiB）。团队版携带在线引导程序。离线部署时需预先安装 WebView2。

[Windows 安装器与 WebView2 模式](https://v2.tauri.app/distribute/windows-installer/) · [Debian 软件包配置](https://v2.tauri.app/distribute/debian/)

## 连接团队服务

在启动器填入管理员提供的完整地址，例如 `https://media.example.org`，然后在团队窗口登录。地址规则如下：

- 公网服务必须使用 HTTPS。
- HTTP 只允许精确的 `localhost`，或回环、私网、链路本地 IPv4/IPv6 地址，用于局域网测试。
- 地址不能内嵌用户名、密码、查询串或片段。连接凭证只能在服务页面输入，不能放进 URL。
- 团队窗口的顶层导航只能留在首次连接地址的同一来源；新窗口被拒绝。若统一登录需要跳转到另一来源，应由团队管理员改为同源登录入口。

团队窗口使用临时、隔离的浏览会话。关闭团队窗口后不保留团队站点的 Cookie 和浏览存储，再次打开需要重新登录。

## 安全边界

- 本地启动器带一个 capability `team-launcher`，只允许本地 `launcher` WebView 调用 `connect_team`。
- 远端团队 WebView 不分配任何 capability，也没有配置 remote URL 的 IPC 访问；因此 Tauri 命令、dialog 和 filesystem 插件命令均不可调用。
- 启动器 CSP 默认拒绝资源加载，只允许自身脚本、样式和本地 IPC；它不能加载远端页面。
- 团队窗口禁用新窗口，并限制顶层导航到所选服务的同一来源；Windows 还关闭原生拖放。
- 团队源码不依赖 `tauri-plugin-dialog`，启动器没有文件输入，远端窗口也没有 Tauri 文件选择权限。
- 构建检查读取启动器权限、Tauri 打包配置和 Cargo 锁文件。安装包审计检查真实载荷中的 sidecar、Python、FFmpeg、LiteRT 和模型文件。Linux 另检查 DEB 的 `Depends` 和包内 ELF 的直接动态链接。系统 GStreamer 及其传递依赖由系统包管理器解析。

Tauri 官方依据：[Capabilities](https://v2.tauri.app/security/capabilities/)、[Configuration](https://v2.tauri.app/reference/config/)。

## 与个人版共存

| 项目 | 个人版 | 团队版 |
| --- | --- | --- |
| 产品 | `CueBack` | `CueBack Team` |
| Tauri identifier | `app.cueback.desktop` | `app.cueback.team` |
| Linux 包 / 二进制 | `cue-back` / `cueback-desktop` | `cue-back-team` / `cueback-team` |
| macOS 应用 | `CueBack.app` | `CueBack Team.app` |

独立 identifier 使两版的应用数据目录不同。个人库、助手绑定和模型设置仍位于个人版的 `app.cueback.desktop` 数据目录；团队版启动器使用 `app.cueback.team`，团队页面本身又使用临时会话。安装或卸载团队版不会改写个人库索引、模型绑定或个人助手文件。团队版也不启动个人助手，因此没有可与之冲突的 sidecar 进程或端口。

## 显式构建与发版入口

团队版只通过 GitHub Actions 的手动入口构建，不跟随普通推送自动发版：

1. 打开仓库的 **Actions → Desktop build**。
2. 选择 **Run workflow**，设置 `team_only: true`。
3. 下载对应矩阵的 `cueback-team-*` 产物；每次构建同时上传 `bundle-report.json`。

`team_only: false` 或非手动触发时，原有个人版矩阵保持原行为；团队客户端目录的普通变更被排除在个人版路径触发之外。该入口只产生验证/预发布安装包，不自动创建 GitHub Release、签名或公证；产物保留 14 天，正式分发仍需另行完成签名和发布。

团队矩阵在对应的原生 runner 上构建。报告按 Rust 目标和安装包格式查找个人版历史基准。[个人版测试安装包与来源](开发记录.md#个人版测试安装包)

| Runner | Rust 目标 | 安装包 | 上限 | 个人版基准（字节） |
| --- | --- | --- | --- | ---: |
| `ubuntu-22.04` | `x86_64-unknown-linux-gnu` | DEB | 16 MiB | 57,850,730 |
| `macos-15` | `aarch64-apple-darwin` | DMG | 32 MiB | 33,087,998 |
| `macos-15-intel` | `x86_64-apple-darwin` | DMG | 32 MiB | 18,831,212 |
| `windows-2025` | `x86_64-pc-windows-msvc` | NSIS | 32 MiB | 328,722,508 |

`bundle-report.json` 中，`artifact_bytes` 是团队安装包的文件大小，`artifact_mib` 按 1 MiB = 1,048,576 字节换算。`personal_baseline_artifact_bytes` 是同目标、同格式的个人安装包文件大小。`savings_bytes` 等于个人基准减团队安装包大小，`savings_percent` 为该差值除以个人基准后乘以 100。没有对应基准时，这三项为 `null`。`installed_binary_bytes` 是客户端可执行文件大小，`installed_tree_bytes` 是审计目录内常规文件的字节总和，不计符号链接。Linux 安装树度量只统计 DEB 内的文件。系统运行时和编解码依赖由系统包管理器单独安装。

任务运行打包配置检查、Rust 格式检查和目标平台单元测试，再检查产物体积及安装树。Linux 通过 apt 安装，macOS 从 DMG 复制应用，Windows 静默安装。四个目标均启动已安装的团队客户端。超限、安装或审计失败及启动时提前退出都会使任务失败。[打包配置检查](../scripts/team-bundle.py)

`e11ee56` 的四个原生任务均已通过。验证制品和打包报告可从私有仓库下载。[团队版构建与制品](https://github.com/XucroYuri/CueBack/actions/runs/46833493773)

| 平台 | 安装包字节数 | 安装包 MiB | 较历史个人包缩小 | SHA-256 |
| --- | ---: | ---: | ---: | --- |
| Linux x64 | 1,974,978 | 1.88 | 96.59% | `4cecd41d3267a0835f351c3b7ef299069e46d88f93414047bb9b1aa184990ea3` |
| Apple Silicon | 1,972,675 | 1.88 | 94.04% | `8bb9760c5bfba2748122a0906a8eed75ebc0d923b8ca0401505acc48db7bab8a` |
| Intel Mac | 2,051,868 | 1.96 | 89.10% | `79a73a4a4831fdba4dd7950960b16e39c22af405354aab55f884f0f342aa2719` |
| Windows x64 | 3,284,126 | 3.13 | 99.00% | `7993bdbfbfa05044df0115b6ba0098bf528abe63f158fecaa2f76b69452ac4d4` |

Windows x64 的个人包与团队包字节数相除为 100.09。这个比较包含两版功能与运行时分配方式的差异。团队版复用系统 WebView2，首次补齐 WebView2 的下载量和运行检索、转码服务的成本另行计量。Windows 与 macOS 的实际影片播放仍需设备验收。

## 本地实测

使用 Debian 12 构建 Linux x64 的 `CueBack Team_0.1.0_amd64.deb`。安装包为 1,973,864 字节（1.88 MiB），比同目标的历史个人安装包少 55,876,866 字节（96.59%）。此构建的 SHA-256 为 `483d8c6f24070a4774022db0b49e968b4023626872297118a3886ee07403064f`。

安装树为 5,066,183 字节（4.83 MiB），其中 `/usr/bin/cueback-team` 为 4,859,064 字节（4.63 MiB）。Tauri 打包器随附的 `libgsttauriasset.so` 占 194,696 字节，用于 WebKitGTK 读取 Tauri 资源。安装包控制信息和 ELF 的直接链接检查均通过。

在干净的 Debian 12 客户端容器中安装此 DEB，使用 Xvfb 启动已安装的团队版。通过启动器打开隔离网络中另一容器的真实团队服务，使用测试页输入生成的令牌。服务用正式的会话、预览和续播接口提供合成样片。两个媒体响应均由服务端确认包含 H.264 视频和 AAC 音频。安装后运行的 WebKitGTK 2.50.6 在约 1.5 秒时分别解码了预览的 38 帧和流式续播的 35 帧，均为 320×180。PulseAudio 虚拟输出为两段播放都采集到了非零 PCM 音频。上述两个 GStreamer 播放插件满足此样片的解码需求。客户端容器未安装 `gstreamer1.0-plugins-bad`、`ffmpeg` 或 `ffprobe`。测试用环境变量关闭容器内的 WebKit 子进程沙箱，并使用测试页控制播放和读取指标。

### 登录后的客户端内存

在同一台 Linux 主机的隔离 Debian 12 容器，个人完整包和轻量团队包先后连接同一个 CueBack 团队服务。两者都打开启动器和已登录的空团队工作台。个人库助手未启动。以 500 ms 采样一次，取每轮 5 次进程树 PSS 的最大值。两版各测三轮并交替先后次序。

| 版本 | 三轮最大 PSS，KiB | 中位值，MiB |
| --- | --- | ---: |
| Linux 个人包的团队窗口 | 261,266 / 260,259 / 260,005 | 254.16 |
| Linux 独立团队包 | 254,829 / 256,566 / 256,605 | 250.55 |

中位值相差约 3.61 MiB（1.42%）。两版进程树都观察到四个进程，系统 WebKitGTK 版本相同。测量排除服务端和 X server，容器内关闭 WebKit 子进程沙箱。尚未测实际播放、Windows 或 macOS 的进程内存。[复验脚本](../scripts/team_memory_bench.py)

本地复验需要 Python 3.11 或更高版本。以下命令适用于 Linux x64。[打包审计脚本](../scripts/team-bundle.py)

```sh
npm --prefix desktop ci
cargo fmt --manifest-path desktop/team-client/src-tauri/Cargo.toml --check
cargo test --manifest-path desktop/team-client/src-tauri/Cargo.toml --locked --features custom-protocol
python3 scripts/team-bundle.py check
python3 scripts/team-bundle.py build \
  --target x86_64-unknown-linux-gnu --bundles deb --max-artifact-bytes 16777216
```

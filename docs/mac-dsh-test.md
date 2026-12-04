# 在 Mac 终端用 DSH 验证 CueBack CLI

在 Finder 挂载 `Download`，打开 Mac 自带的“终端”。先核对服务地址、网络和测试令牌的授权范围。下面这条命令适用于现场可信局域网的 `cinema-sample`。它会在 **CueBack token** 隐藏提示处等待输入 Agent 密钥，然后由 DSH 执行检查。密钥可从工作台的「我的账号」签发。不要把令牌粘贴到 DSH 或 shell 命令中。

```sh
/bin/sh '/Volumes/Download/CueBack/团队测试/账号与建库试用版/macos-test/run.sh' --server 'http://192.168.1.10:18319' --allow-insecure-lan --library 'cinema-sample' --query '电影镜头'
```

从任何工作目录都可启动。Mac 需要已配置、能调用 shell 工具的 `dsh headless` 以及 DSH 所用的 `node`。脚本兼容系统 `/bin/sh` 和 Bash 3.2。它从本机临时工作目录运行 `dsh headless - < ./task/prompt.zh-CN.md`，中文任务原文可供投放前审阅。[中文 prompt](../client/macos-test/prompt.zh-CN.md)

## 投放布局

将验证包的三个文件放入既有两个 CLI ZIP 旁的 `macos-test` 子目录。ZIP 名称保持如下。

```text
/Volumes/Download/CueBack/团队测试/账号与建库试用版/
├── CueBack-CLI-macOS-Apple-Silicon.zip
├── CueBack-CLI-macOS-Intel.zip
└── macos-test/
    ├── run.sh
    ├── check.mjs
    └── prompt.zh-CN.md
```

其他环境可整体搬移，或用 `--packages '/另一个目录'` 指定 ZIP 所在处。`--server` 接受最终服务源（协议、主机、可选端口），也可设置 `CUEBACK_TEST_SERVER`。HTTPS 可写为 `--server 'https://media.example.org'`。回环地址支持 HTTP，可信私网 IP 的 HTTP 需要显式 `--allow-insecure-lan`。库名或库 ID、查询都可替换。同名库请用管理员给出的确切库 ID。

启动器识别 Apple Silicon、Rosetta 和 Intel。它先查找用户级测试安装、`PATH`、`~/.local/bin/cueback` 和团队应用内的 CLI，仅自动复用与本版架构摘要相符的文件。需要安装时先复制 ZIP 到本机、按预置发布摘要校验、用系统 `ditto --qtn` 保留隔离属性解包，再校验包内 `cueback`。CLI 安装在 `~/Library/Application Support/CueBack DSH/cli/` 下的架构与摘要专属目录。两个 ZIP 都含 `cueback` 和 `SKILL.md`。从维护者的可信渠道取得启动脚本及这些摘要。

| 架构 | 发布 ZIP SHA-256 | 包内 CLI SHA-256 |
| --- | --- | --- |
| Apple Silicon | `bb95aac9a4b4459e605056b0ecf1a792a584582a3c6888335f94b67b8aca5b3f` | `4075615e6c56f2537b02c308c4233a9f7a450aaf0294a1f61484d01309d9a7e6` |
| Intel | `92627d516f36a83cad01e79eeaeafd6d33bd38fd70d24293aabc4d452f45faf3` | `081f8126bbda3accd473cde7068c51d0036bfb4584786a8b41937c9d5f1436c1` |

指定绝对路径可用 `--cli '/Applications/CueBack Team.app/Contents/MacOS/cueback'`。测试其他版本再加 `--cli-sha256` 和维护者独立提供的该版本摘要。若 macOS 阻止执行，保留错误并按所在团队的软件签名和分发流程处理。桌面 DMG 和 CLI ZIP 分开发放。GUI 安装、启动、画面与声音需要现场另行检查。

## 认证、结果与失败

默认每次用测试令牌登录到 `/tmp` 下独立的私有目录。若希望复用已有 Mac CLI 登录，加 `--reuse-login`。启动器只读取权限合规的个人配置，先核对服务源，再用私有副本运行。默认与复用模式都在认证后运行真实 `status` 并核对 URL、团队模式和协议，再启动 DSH。个人登录配置和 shell 启动文件保持原状。

DSH 执行 `status → libraries → search → clip → prepare --wait → preview`，搜索只带从授权列表选出的库 ID。成功要求搜索与详情的片段、素材、库、修订号、原片时间一致，满足 `0 ≤ play_start_ms ≤ start_ms < end_ms ≤ duration_ms`。命中相对预览起点为 `start_ms - play_start_ms`。下载后的字节数与 SHA-256 必须和 CLI 回执一致。本机有 `ffprobe` 时还测量 MP4 时长，和 `end_ms - play_start_ms` 的允差为 250 毫秒。缺少 `ffprobe` 时，报告标记 `ffprobe_unavailable`，原片时间和下载回执仍会校验。

终端会打印本机 `/tmp/cueback-mac.XXXXXXXX/report.json` 的实际路径，**只需回传这个 JSON**。它包含通过状态或失败阶段、退出码、CLI 与服务版本、所选 ID、修订号指纹、毫秒时间、预览大小及摘要。原始响应、标题、字幕、查询、完整预览和令牌不进入报告。退出时清理临时凭据和 MP4。报告留在本机临时目录，到手后请及时取走。

`unauthorized` 表示服务拒绝令牌。`library_not_authorized_or_missing` 需要复核库授权和名称。`empty_search` 是成功查询得到零项，整条验收尚未完成，可用已知会命中的词重跑。`wrong_service_origin` 需复核指定 URL。CLI 失败保留退出码和结构化错误码，服务有 HTTP 状态时一并记录。DSH 自身非零时，启动器返回它的退出码，报告同时保留已发生的 CLI 错误。DSH 的原始诊断留在终端。DSH 返回成功却没有实际执行检查时，报告为 `dsh_did_not_run_check`。

维护者可在开发机运行 `python3 -B -m unittest discover -s tests -p 'test_macos_dsh.py' -v`。测试使用 `client/dist` 中已有的 CLI 和本机回环服务，生成样片需要 `ffmpeg` 和 `ffprobe`。Mac 现场命令使用系统 shell 和 DSH 自带的运行工具。

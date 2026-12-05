# 参与 CueBack 团队试点

## 反馈问题

从 [Issues](https://github.com/XucroYuri/CueBack/issues) 选择「团队试用反馈」。标题写明发生问题的动作，例如「给成员授权后，浏览器仍看不到片库」。提交时注明服务版本或提交号、部署方式、客户端系统、最少复现步骤和预期结果。涉及查询或建库速度时，记录素材总时长、窗口数、是否正在扫描和实际等待时间。

先在本机删去密码、令牌、Agent 密钥、私有片名和原片路径。使用脱敏截图或合成短片即可复现的，不上传原始媒体。权限泄漏等安全问题请直接联系项目维护者。

## 提交实现

1. 从最新 `main` 建个人分支，每个 PR 聚焦一个 Issue 或可独立复验的改动。把分支推到自己有写入权限的仓库，再发往 `main` 的 PR。
2. 在 PR 写明要解决的使用问题、改动的可见行为和实测结果。UI 改动附一张脱敏截图。涉及权限、持久化、模型和播放器时，分别说明涉及的数据以及如何回归。
3. 核对正在进行的 Issue 与 PR 后再开始实现。如果已有分支在处理同一问题，在对应 Issue 协调如何拆分。维护者通过 PR 审查后合并。

## 在本机复验

```sh
python3 -W error::ResourceWarning -m unittest discover -s tests -q
node tests/ui_team_onboarding.mjs
node tests/ui_team_members.mjs
node tests/ui_workbench.mjs
```

浏览器回归需要 Google Chrome。服务端媒体测试需要 FFmpeg。在内部 NAS 复验时，请写明使用的片库规模、是否为首次索引、客户端如何连接，区分现场实测和模拟测试。[团队部署与验收](docs/局域网试点.md)

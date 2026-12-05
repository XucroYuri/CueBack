# CueBack 闪回（团队版）飞牛上架方案

## 开发者申请用语

计划上架「CueBack 闪回（团队版）」，帮助影视与动画团队用自然语言检索 NAS 上的视频素材，定位并预览原片中的相关片段，由管理员统一管理成员和片库权限。

## 从团队试用到商店版本

建议首发 x86_64 原生 FPK，沿用包名 `cueback-team` 和现有数据布局。Docker 继续用于其他部署环境。小版本可以直接申报，关键在于提交内容、签名和真机验收。官方允许只提交一个平台。`0.1.4` 是当前飞牛安装包版本，服务端仍报告 `0.1.2`。锁定拟发布的源码提交后，测试与提交使用同一份最终签名包及其 SHA-256。[上架流程](https://developer.fnnas.com/docs/quick-started/publish-application/) · [飞牛原生包](fnos.md)

1. **开发者身份与签名。** 提交平台账号申请并完成激活。维护者在受控环境生成私钥和 CSR，只把 CSR 上传开发者中心，下载开发者证书。由本人的有效证书签名。现有构建脚本支持 `--sign` 使用已导入证书，也支持 `--key` 和 `--cert` 指定文件。正式包与本地调试包分目录归档，记录对应提交、架构、包版本与校验和。[官方签名流程](https://developer.fnnas.com/docs/quick-started/app-signing/) · [构建脚本](../scripts/build-fnos.py)
2. **测试最终签名包。** 在拟支持的硬件和 fnOS 版本上，从应用中心验收全新安装、无目录授权时的自动启动、授权后第一次登录、索引和预览、撤权、升级保留账号和数据、卸载。单独测模型缺失、错误及内存不足。当前无签名包的回调测试只能作为开发验证。用原创或已获授权的小样片记录完整流程，保留测试系统版本、硬件、截图、问题与结果。[官方测试要求](https://developer.fnnas.com/docs/quick-started/publish-application/)
3. **商店资料。** 核对包清单中的名称、维护者、版本、架构、已验证的系统范围和更新说明。准备真实的「添加片库 → 输入描述 → 播放命中片段」截图、支持联系方式、用户协议和隐私政策。说明视频、索引、账号数据和缓存如何处理，语义模型如何由管理员提供，未加载模型时可以使用片名及字幕检索。核对运行时、FFmpeg/x264 等依赖的分发许可和对应源码，截图采用有展示权的素材。模型权重继续外置；如拟随包分发，先核对该权重版本的许可。[上架协议](https://developer.fnnas.com/app-publishing/) · [材料要求](https://developer.fnnas.com/docs/quick-started/publish-application/)
4. **审核与上线。** 在开发者中心创建应用，上传签名 FPK，核对解析出的平台、版本和系统要求，补充截图和审核说明。审核说明提供无真实团队数据的测试素材、操作步骤和可选模型依赖。审核通过后，在待发布版本上执行「发布上线」。后续更新重复签名、验证、审核和发布流程。[开发者中心](https://developer.fnnas.com/console) · [官方发布步骤](https://developer.fnnas.com/docs/quick-started/publish-application/)

## 针对首次授权体验的开放 API 方案

本次安装修复沿用「应用设置 → 授权目录」。可在后续商店版加一个从飞牛桌面打开的管理员设置页，显示应用是否已取得媒体和模型目录授权。该页可独立于模型和索引启动，从而在安装后立即提供可操作的页面。普通同事继续在浏览器或桌面客户端使用现有团队账号。[开放 API 总览](https://developer.fnnas.com/api/overview/)

- **选择共享目录。** 飞牛管理员在宿主设置页点击「选择素材目录」或「选择模型所在目录」，通过 `pickSharedFile` 打开系统选择器；对已填写的路径可以用 `authorizeSharedFile`。两项均按目录授权。配置模型时再从已授权目录选取 `.litertlm` 文件。官方列出的共享授权能力版本为 fnOS `1.2.0401`、飞牛 App `1.34.0`。旧环境保留手动授权。[共享授权路径](https://developer.fnnas.com/api/authorization/shared-access/)
- **核验与降级。** 接入 JS SDK 时，包清单声明 `micro_app=true`，资源配置按实际调用声明 `trim.file.sharedAccess`。宿主页面走选择器；独立浏览器若启用平台授权，使用 `openAppAuth`、同源回调和一次性 `state`。通过后端查询 `trim.file.getSharedAccessibleFolders` 同步授权，并按当前用户的权限校验可访问内容。系统 `TRIM_API_TOKEN` 仅供飞牛服务端进程使用，团队成员和本地 Agent 使用 CueBack 自身的凭证。当前打包服务有显式环境白名单，接入时应限定令牌只传给需要调用平台接口的进程。[SDK 与后端调用](https://developer.fnnas.com/api/calling/) · [权限说明](https://developer.fnnas.com/api/authorization/overview/)
- **分清两次授权。** 飞牛管理员授权解决包用户能读取哪些目录，CueBack 管理员分配片库决定团队成员能浏览哪些候选。首发聚焦管理员明确共享给团队的素材。将来如支持个人 NAS 目录，应引入可验证的 fnOS 用户身份、个人授权和文件 ACL 核验。[授权方式选择](https://developer.fnnas.com/api/authorization/overview/)

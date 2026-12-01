# 更新服务部署记录

当前稳定版 **1.1.0** 于 2026-11-30 发布，支持 Codex 通过原生 MCP 调用套图工作台。MCP 与桌面端共用套图队列，支持「边套边传」和「先套再传」。稳定通道版本清单已验签，公开下载的 210,247,056 字节安装包与本地验收包的 SHA-256 一致。[下载 1.1.0](https://taotu.htcerp.app/updates/stable/Taotu-Workbench-Setup-1.1.0-x64.exe) · [MCP 验收](../../release/candidates/1.1.0/MCP验收.md)

**1.0.8** 于 2026-11-30 发布。套图运行中可以独立配置、预览和排队下一批。导出进度页使用全宽批次选择器，显示套图与云图上传进度，并提供按批次续传、调整上传顺序及交付操作。正式下载文件共 195,251,709 字节，SHA-256 与本地候选包一致。[下载 1.0.8](https://taotu.htcerp.app/updates/stable/Taotu-Workbench-Setup-1.0.8-x64.exe) · [本地验收](../../release/candidates/1.0.8/本地验收.md)

**1.0.7** 于 2026-11-27 发布。「边套边传」和「先套后传」共用本地保存目录与命名流程。边套边传通过 PSD 专用账号自动上传，整批确认后在所选位置自动出表。成品 JPG 长期保留在本地，原四个运营账号与专用账号共用公司上传并发池。ERP 下载和 1.0.6 更新器分别校验了同一份 195,240,729 字节的安装包。[ERP 产品页](https://htcerp.app/software) · [下载 1.0.7](https://taotu.htcerp.app/updates/stable/Taotu-Workbench-Setup-1.0.7-x64.exe) · [发布验收](../../release/software-page-1.0.7-verification.json) · [导出验收](../../release/candidates/1.0.7/导出验收.md)

**1.0.6** 于 2026-11-27 发布，支持云图边套边传、逐图绑定与分批交付 Excel。云图正式后端已启用套图接入。ERP 产品页与 1.0.5 更新器分别完整下载了 195240257 字节的安装包，SHA-256 均与验收候选一致，1.0.5 更新器验签通过并进入可安装状态。[产品发布页](https://htcerp.app/software) · [下载 1.0.6](https://taotu.htcerp.app/updates/stable/Taotu-Workbench-Setup-1.0.6-x64.exe) · [发布验收](../../release/software-page-1.0.6-verification.json)

**1.0.5** 于 2026-11-26 发布，修复批量导出时因本地 PSD 模板缓存残缺而报错的问题。1.0.4 更新器已验签并完整下载，在隔离环境完成覆盖安装，模板、设置和批次记录文件均通过字节比对。[下载 1.0.5](https://taotu.htcerp.app/updates/stable/Taotu-Workbench-Setup-1.0.5-x64.exe) · [升级验收](../../release/update-client-1.0.5-verification.json)

**1.0.4** 于 2026-11-25 发布，修复多模板 NAS 导出时顺序编号重复。发布当时产品发布页与稳定通道已核对为同一份 Windows x64 安装包，1.0.3 更新器已验签并完整下载。[ERP 软件发布页](https://htcerp.app/software) · [下载 1.0.4](https://taotu.htcerp.app/updates/stable/Taotu-Workbench-Setup-1.0.4-x64.exe) · [公开入口验收](../../release/software-page-1.0.4-verification.json)

**1.0.3** 于 2026-11-25 发布。1.0.2 更新器已发现新版并完整下载，签名、195,199,963 字节大小和 SHA-256 均已核对。正式 NAS 已升级，使用合成成品验证了两批交付、自动合表和本机清理。[公开入口验收](../../release/software-page-1.0.3-verification.json) · [NAS 联调](../../release/nas-live-1.0.3-verification.json)

**1.0.2** 于 2026-11-25 发布。1.0.1 客户端验证了签名，自动升级并重启至 1.0.2。37 个测试资料文件全部通过哈希核对。[发布与验收记录](../../release/1.0.2-发布验收.md)

1.0.2 支持按套开始上传、整批核对 Excel 后清理本地临时成品，以及断点恢复时向 NAS 申请新的复核。本机候选和 NAS 负责人分别用 42 张和 110 张测试图完成正式 NAS 联调。

**1.0.1** 于 2026-11-25 发布。在 ERP 页面取回的 Windows x64 安装包共 195,183,870 字节，SHA-256 为 `e32ec1287e1f6ccde9421cb95a4c13c738d8daeac176dfb296206213d67d9204`。[ERP 软件发布页](https://htcerp.app/software) · [下载 1.0.1](https://taotu.htcerp.app/updates/stable/Taotu-Workbench-Setup-1.0.1-x64.exe)

1.0.0 客户端已发现 1.0.1，并校验了签名及完整安装包。使用下载的安装包在独立目录升级 1.0.0 后，新版显示「当前版本 v1.0.1」。配置、待传成品与封存清单均通过升级前后的字节比对。报告位于 `release/software-page-1.0.1-verification.json`、`release/update-client-1.0.1-verification.json` 和 `release/upgrade-1.0.1-verification.json`。

Windows 客户端通过真实 NAS 为两位测试运营交付了 3 批共 18 张图。三份 Excel 的 SKU、前导零、图位和公开链接逐格通过核对。18 条链接均经匿名 HTTPS 取回，内容与本机原图相同。客户端确认最后一张 JPG 后，分别经过 5.43 秒、5.46 秒和 5.37 秒确认工作簿就绪，耗时包含轮询间隔。Chrome 已打开图片。Cloudflare 对 Python 默认 urllib 的请求返回 403 和错误码 1010。明细见 `release/nas-live-1.0.1-verification.json`。

首个正式版 **1.0.0** 于 2026-11-24 发布。套图工作台支持本地文件夹导出，以及按运营和入队日期归档的 NAS 导出。每批配对独立交付图片与 Excel。已从海天城 ERP 软件发布页的下载按钮取回 Windows x64 安装包，大小为 195179984 字节，SHA-256 为 `bc9d89ccac34696107280d834dbe99f70a5d3e3e15f8b1a7d601193cfe87c6a0`。签名和下载校验结果见 `release/software-page-1.0.0-verification.json`。[云端软件发布页](https://htcerp.app/software)

0.6.0 桌面端显示「更新到 v1.0.0」，1.0.0 桌面端显示「当前已是最新版本」。0.6.0 更新器从正式地址完整下载后通过了安装前校验。结果见 `release/update-client-1.0.0-verification.json` 和 `release/update-download-1.0.0-verification.json`。

已通过 Cloudflare 插件部署并实测 HTTPS，2026-11-06（北京时间）。兼容日期按 Cloudflare 当时 UTC 日期 2026-11-05 设置。

- `yuntu.htcerp.app` 绑定原 `yuntu-workbench` Worker。`/updates/stable/latest.yml` 返回 1.1.3，安装包 HEAD 返回 200，大小与清单一致。未修改云图代码、发布清单、私有桶访问策略或旧 dev 地址。已有云图客户端不会因新增域名自动改用新地址。
- `taotu.htcerp.app` 绑定 `taotu-workbench-updates`，仅用于套图更新。绑定独立私有 R2 桶 `taotu-workbench-releases`。无公开写入接口，仅允许明确的版本清单与安装包路径，其他对象不公开。
- `htcerp.app` 原有 `xuanpin` 绑定保持不变。

桌面端从 0.3.1 起支持远程更新。每天首次启动会后台检查，也可以手动检查。下载后验证 Ed25519 签名所对应的 SHA-256 与大小，安装前再次校验。任务保存成功后退出、安装并自动重启。本地文件夹模式支持离线套图。NAS 模式经 SMB 向指定交接区写入成品与清单。0.3.0 及更早版本可从软件发布页手动下载安装包。

清单 `/updates/stable/latest.json` 不缓存，内容为签名信封 `{payload,signature}`，均为 Base64。安装包按版本长期缓存。R2 条件写入原子占用版本，避免同时上传互相覆盖。发布接口需要 `PUBLISH_TOKEN`，公共路由不能访问占用记录。网关流式返回完整文件，不支持断点下载。本版未包含新模板方向协议衔接与进一步的预览性能优化。

## 发布新版

更新 `workbench/desktop/package.json`，构建并验证后运行：

```
node workbench/updates/publish.cjs <安装包> <签名私钥> <发布令牌文件> <更新说明文本>
```

脚本分片上传安装包，下载公开文件校验 SHA256，最后发布签名清单。私钥和发布令牌仅保存在发布电脑，禁止打进安装包或提交 GitHub；客户端只带 `update-public-key.pem` 公钥，私钥需妥善备份并保持稳定。

Worker 启用 `nodejs_compat`，绑定 `RELEASES` 桶和 `PUBLISH_TOKEN` secret；重新部署保留 secret。异常中断若遗留 `.claims/<安装包名>`，管理员确认无活动上传、无已完成版本后才能清理，不能覆盖已发布版本。

客户端测试：`node --test workbench/desktop/test-updater.cjs workbench/desktop/test-install-update.cjs`。本地发布与安装报告位于 `release/*verification.json`。

源码 `worker.mjs`；路由与读写边界测试：`node workbench/updates/test-worker.mjs`。部署资源定位见 `deployment.json`，不包含凭据。实际访问报告保存在本地 `.analysis-temp/update-domains-verification.json`。



# 套图工作台原生 MCP 实施计划

**现行导出口径**　1.0.10 的 MCP 新批次提供「边套边传」和「先套后传」两种模式。下文记录原实施计划，其中 NAS 项用于历史任务兼容验证。

**目标**　Codex 能通过本机 MCP 像操作桌面工作台一样选模板、看预览、调印花、运行批次并取得交付结果。桌面窗口和 Codex 共用同一个后台、模板库和任务队列。

**架构**　安装包内置 `stdio` MCP 启动入口，由 Codex 启动。MCP 入口和 Electron 界面都接入同一配置目录的工作台后台，业务实现沿用现有 Python `Service`、模板解析、渲染、队列和导出。后台按需启动，独立于窗口和 MCP 会话的生命周期。

**技术栈**　现有 Electron 桌面程序、内置 Python 3.12、官方 MCP Python SDK、本机 HTTP。以工作区的 1.0.8 源码为开发基线，使用隔离配置目录和独立候选包验收。

## 1. 先接通原生入口和后台

新增 `workbench/backend_process.py`、`workbench/mcp_stdio.py`。修改 `workbench/server.py`、`workbench/desktop/main.cjs`、`workbench/desktop/installer_helper.py`。新增 `workbench/tests/test_backend_process.py`、`workbench/tests/test_mcp_stdio.py`。

- [ ] 统一从已配置的桌面数据目录接入。安装版使用安装配置，便携或测试版允许明确指定目录。MCP 和桌面同时启动时复用现有文件锁选出一个后台，由该后台持有队列和运行状态。原子更新 `server.json`，连接前检查进程和健康响应是否属于同一配置目录。启动中的客户端等待健康响应，失效的发现记录可恢复。
- [ ] 把 Python 后台从 Electron 的 stdin 生命周期移到独立进程。MCP 首次需要工作台时启动后台，桌面启动时连接同一实例。关闭窗口或断开 Codex 时后台继续。显式退出后台或安装更新时，沿用工作台现有的停止、保存与排空流程。按需启动时仍传入内置运行时和 `MOCKUP_NODE`，使云图上传器可用。
- [ ] MCP 使用同一个安装目录下的 Python 和 SDK，通过标准 `initialize`、`tools/list`、`tools/call` 注册 `get_capabilities`。返回工作台版本、接口版本和实际可用的功能。MCP 的 stdout 只传协议消息，日志走 stderr 或本地日志。
- [ ] 验收先做无窗口调用。两个客户端同时冷启动同一配置，得到同一后端实例 ID。断开任一客户端后，另一个仍能查询同一实例。用两个隔离配置目录测试任务互相不可见，用失效的发现记录测试重新启动。候选包用实际 Codex 主机验证断开后后台仍存活。

## 2. 让 Codex 能选素材、看模板、调效果

新增 `workbench/mcp_tools.py` 和 `workbench/tests/test_mcp_tools.py`。扩展 `workbench/server.py` 的本机版控接口，复用 `workbench/catalog.py`、`workbench/service.py`、`workbench/artwork_adjust_service.py` 和 `workbench/core/artwork_selection.py`。

- [ ] 从现有功能接出模板查询、导入、兼容性检查和场景配置。模板结果包含 `template_id`、模板 SHA-256、场景 ID 和顺序、换图与固定图位、识别出的换图实例及兼容性提示。导入到后台任务时返回任务 ID。
- [ ] 接出素材扫描、分组、筛选和指定图片选择。工作台中的文件选择用明确路径传入。接出真实预览、整套总览和现有印花调整能力，包括裁边、像素或物理尺寸、DPI、适配、方向、位置和缩放。单款位置覆盖按现有工作台支持范围生效。
- [ ] 验收用一份实际 PSD 和两张印花。Codex 找到对应模板，能读到换图位和固定图位，调其中一张印花的位置后能看到新预览。用桌面打开同一模板核对场景和参数。默认状态结果只返回摘要，单独调用预览时取图。

## 3. 让生产批次携带准确的 SKU 和图位

新增 `workbench/batch_contract.py` 和 `workbench/tests/test_mcp_batch_contract.py`。修改 `workbench/service.py`、`workbench/task_queue.py`、`workbench/core/export_naming.py` 和 `workbench/nas_export.py`。

- [ ] 连通 `plan_batch` → `submit_batch` → `get_batch`。`plan_batch` 接收批次清单路径。清单内的模板项记录 `template_id`、模板 SHA-256 和 `scene_id` 到 `slot` 的映射，印花项记录原图路径、原图 SHA-256、业务 `sku` 和使用的模板，导出项记录格式、输出目录和交付模式。预检返回 `plan_id`、预计套数和图数、文件名样例及问题。`submit_batch` 接收 `plan_id` 和 `request_id`，再次核对输入和模板指纹后创建任务并立即返回 `batch_id`。任务启动遵循现有队列顺序和暂停规则。
- [ ] 给批次登记幂等请求 ID。重发相同请求得到同一批次，重用 ID 但更换计划时返回冲突。显式映射优先用于 MCP 批次，已有桌面批次继续用原命名配置。提前检出 `SKU + 图位` 重复、输出路径重名和云图缺主图等实际问题。
- [ ] 生产映射区分源路径、PSD 场景 ID、平台图位和实际相对文件名。两张印花即使原文件名相同，只要路径和业务 SKU 不同，成图和链接也应按各自 SKU 对齐。Codex、工作台、云图和回执均使用本批传入的业务 SKU。
- [ ] 验收预检、提交、查询的图数一致。预检与执行之间换掉 PSD 或印花时给出可定位的冲突。并发重发同一请求只生成一个任务。用多模板或父子体样例核对显式 SKU 和平台主图位置。

## 4. 提供完整进度、回执和补跑能力

修改 `workbench/cloud_export.py`、`workbench/nas_export.py`、`workbench/task_queue.py` 和 `workbench/mcp_tools.py`。新增 `workbench/tests/test_mcp_delivery.py`，复用现有本地队列和云图断网用例。

- [ ] `get_batch` 按 `batch_id` 返回渲染进度、上传进度、已完成数和失败摘要。结果可分页读取，每项包含 `sku`、`slot`、`scene_id`、本地成图或 NAS 路径、成图 SHA-256、已确认的云图 URL 和错误信息。批量填表直接读取同一份结果清单文件，云图链接表也返回实际文件路径。
- [ ] 接出排队、暂停、继续和重试，调用显式携带目标批次。渲染失败按批次账本补失败项，上传失败复用已生成的图片，只继续缺失上传。回执齐全后记录可回填状态，部分失败保留逐项结果。
- [ ] 验收先走本地导出，再走云图模拟服务和 NAS 测试夹具。故意中断上传，重连后查回同一 ID，成功成图哈希一致。交付清单可由上架 Skill 按 `SKU + 图位` 回填一份真实类目样板，核对主图和其他图位。

## 5. 候选包联调，再逐项补齐覆盖

修改 `workbench/desktop/build.py` 和 `使用套图工作台.md`。新增 `workbench/desktop/test-mcp.cjs` 用于候选包的进程和协议联调。

- [ ] 使用支持现有 Windows x64 Python 运行时的官方 SDK，锁定依赖并随安装包提供。以发行后的固定入口注册 MCP，验证中文安装路径、配置目录和文件路径，确认运行时可离线启动。使用候选包走一次从旧版保留个人配置、队列和历史的升级。
- [ ] 首轮交付一份隔离候选包。用实际 Codex 客户端完成冷启动、模板检查和预览、两款印花出图、关窗和断开后继续、云图回执以及上架表回填。保留同一任务 ID、出图数量和 SKU 图位核对记录。
- [ ] 跑通主链后，以现有桌面操作为清单逐项核对。补齐高级单图调整、素材批量处理、场景和队列细调、历史和偏好、缓存管理。选择器和打开目录操作用结构化路径交互。每项在候选包上确定可用后更新 `get_capabilities`。

## 验证命令

仓库根目录运行现有测试入口，新增 `test_*.py` 会被自动收集。

```powershell
& '.\通用PSD高速套图_正片叠底_2套并行便携版\runtime\python.exe' -I -B '.\workbench\tests\run.py'
```

通过条件为新旧预览、队列、导出、云图及 NAS 测试通过。前期沙箱中本机 HTTP 和硬链接操作遇到权限限制，这两项在 Windows 候选机环境复验并单独记录。

生成独立候选包。

```powershell
& '.\通用PSD高速套图_正片叠底_2套并行便携版\runtime\python.exe' -I -B '.\workbench\desktop\build.py' --candidate
```

以候选包安装后的 MCP 入口执行 `codex mcp add`，在 `codex mcp list` 和实际 Codex 会话中确认工具可见并能运行。最终验收以候选安装版和真实 PSD 的结果为准。

参考资料。[Codex 本机 MCP 配置](https://learn.chatgpt.com/docs/extend/mcp?surface=cli) · [官方 MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)

# 套图工作台 NAS 导出接口

桌面端继续调用本机工作台。接口使用 JSON，POST 请求沿用请求头 `X-Workbench: 1`。后端负责 SMB 写图、提交清单和校验 Excel。

## 开始导出

`POST /api/batch` 和 `POST /api/queue/add` 沿用现有模板、印花、场景和渲染设置。选择 NAS 时，在请求顶层附上 `nas` 对象。

```json
{
  "nas": {
    "operatorId": "peter",
    "product": "帆布画"
  }
}
```

- NAS 设置使用运营 `operatorId` 和可选产品名 `product`。产品名省略或留空时沿用导入 PSD 的文件名，去掉扩展名。旧客户端可以继续传 `parentDirectory`，后端检查目录归属，并将新批次归到该运营的根目录。本地导出继续使用 `output`。
- 默认将批次放在运营目录下。按产品分组的工作台可在配置目录的 `nas-preferences.json` 中记录 `"groupedOperators": ["peter"]`。选择此运营后会自动使用 `Peter/帆布画/2026-11-24 帆布画`。接口也支持逐批传 `groupByProduct: true` 或 `false`。两种方式都由工作台预留目录，同日同品再次导出会追加序号。
- 队列在入队时锁定工作台本地日期，直接导出在启动请求时锁定。例如 24 日晚加入的两批依次使用 `Peter/2026-11-24 帆布画` 和 `Peter/2026-11-24 帆布画-2`。次日执行、重启及重试沿用原归档日。多台工作台同时导出时，只有一台能创建同名目录，其他批次继续取下一号。已交付的旧批次继续使用原目录、清单和链接。
- `sourceDirectory` 给出相对于 `incoming/成品` 的本批目录。共享盘可用时，入队即预留目录。离线时，队列保存预计目录和 `archiveDate`，恢复连接后按原日期确认可用序号。`directoryReserved` 为真表示该目录已经预留。产品名中不适合文件夹的字符只在目录名中替换。
- NAS 模式自动生成 JPG 并保存独立的本机续传文件，可以省略 `output`。普通请求使用原有 `output` 及本地格式。直接提交 NAS 时保存最近使用的运营、产品和父目录，`GET /api/state` 的 `nasPreferences` 可在离线时读取。
- 直接启动返回 `task_id` 和 `exportId`。队列入口照常携带 `request_id`，返回队列 `id` 和 `exportId`。重复加入同一队列请求可取回同一编号。历史记录的 `nas`、队列行的 `nas` 和当前任务的 `nasExportId` 用于定位本批。
- Excel 的 SKU 采用当前产品命名规则，保留原名、起始号、自定义格式和前导零。产品命名含 `{index}` 时，同一次 NAS 导出的各模板接续编号。平铺时每张图片仍按平铺规则命名。图位按本次选中的有效场景顺序连续编号，模板第一个启用场景必须入选。例如选模板场景 1 和 3，对应本批图位 1 和 2。重复的 SKU 和图位在启动前返回具体冲突来源。

## 前端调用

| POST 接口 | 请求 | 返回或作用 |
|---|---|---|
| `/api/nas/locations` | 空对象 | 成品根目录、已有运营目录及最近选择。运营使用现有 Windows SMB 权限 |
| `/api/nas/preview` | 与 NAS 批量导出相同的业务参数 | 只读预计目录、归档日期、产品、SKU 数量、图片数及最多 9 个命名示例。每项含素材、SKU、模板场景号、本批图位和目标文件名 |
| `/api/nas/status` | `exportId`，可选 `includeItems: true` | 返回本批目录及交付状态。请求明细时，只有校验通过的 `ready` 回执才返回 `items`，每项包括文件、SKU、图位、哈希与正式图片链接 |
| `/api/nas/retry` | `exportId` | 续跑原任务。已有完整本机成品时直接补交，已封存的请求重用原始字节 |
| `/api/nas/control` | `exportId`、`action`（`pause`、`resume` 或 `stop`） | 控制本批后台上传，已经开始的写入会先完成 |
| `/api/nas/open-folder` | `exportId` | 打开本批 NAS 成品目录 |
| `/api/nas/open-workbook` | `exportId` | 重新验证本批回执和工作簿后，用本机默认程序打开 Excel |
| `/api/nas/save-workbook` | `exportId` | 重新验证后弹出另存为，默认名为「批次时间 产品名称 SKU套数.xlsx」，取消返回 `cancelled` |

队列的每一行保存本组 PSD 和配套印花，`nas` 包含产品、运营、归档日期和本批目录。当前批生成并保存本机清单后，队列可开始渲染下一组。`nas.localImageCount` 记录本机已生成张数，`nas.writtenImageCount` 记录本轮已确认写入或核对过的文件数。`nas.lastImageWrittenAt` 和 `nas.excelReadyAt` 是客户端确认最后一张图片及 Excel 的 Unix 秒数。前端可在导出前展示标注为示例的链接。就绪后按该行的 `exportId` 获取正式链接和表格。历史记录的原 `/api/resume` 也支持继续 NAS 任务。

## 状态与恢复

### 大批次与汇总 Excel

- 每份 NAS v2 清单最多 20,000 张成品图和 16 MiB，回执读取上限为 32 MiB。可在一份清单内交付时沿用原流程。超出任一上限时，工作台自动按完整 SKU 拆为多份清单，沿用整批原有 SKU、图位、成品目录和命名顺序。
- 预检、开始导出或入队时可读取 `partCount`。任务队列与历史使用一次导出的主编号，分批状态用 `readyParts` 表示已核验批数。每份 NAS 清单有独立编号，主编号与分批边界保存在同一个封存计划中。续传按原编号重放原内容，已提交的清单可以复用。
- 所有分批回执及原工作簿核验通过后，工作台按 SKU 和图位生成一个本机汇总工作簿。用户从原任务点击「导出 Excel」可直接保存汇总表。分批原表保留在 NAS 对应结果目录。清理时仍需核对各分批的 NAS 结果及本机成品。
- 部署顺序为先升级 NAS 索引器，再启用新版工作台。[NAS 索引器补丁](./nas-20k-indexer.patch) 基于 1.0.2 部署的 `request-index-102.mjs`。上线需在隔离共享验收真实尺寸成品的 20,000 和 20,001 张、长文件名、分批复核和恢复。

| 交付状态 | 建议显示或操作 |
|---|---|
| `queued`、`prepared`、`rendering` | 已排队、准备中、正在套图 |
| `stopped`、`interrupted`、`render_incomplete` | 显示原因，允许继续原批次 |
| `staged`、`waiting_connection`、`upload_paused` | 本机成品已生成，分别等待上传、等待自动重连、等待用户继续 |
| `publishing`、`submitting`、`transfer_failed` | 显示写入进度或错误，连接恢复后可重试交付 |
| `awaiting_result`、`waiting_for_images`、`read_error` | 等待 Excel、查看缺图明细或刷新。后台约每 5 秒查询一次，约 90 秒后标记 `pollTimedOut` 并改为每 30 秒查询，也可按原编号手动刷新 |
| `batch_mismatch`、`invalid_request`、`request_conflict`、`verification_failed` | 展示差异或错误，保留批次和原请求。修改内容应发起新批次 |
| `ready` | 显示「导出 Excel」及「打开成品目录」 |

同一工作台所有批次共用两个 JPG 写入线程。新写的成品在独占批次目录内通过同目录临时文件、流式 SHA-256、刷盘和禁止覆盖的改名发布。已存在的文件和改名结果不明确的文件须核对目标内容。只有整批确认就位才封存和提交清单。NAS 核对实际成品后返回回执，工作台再核对清单、图位、链接和工作簿哈希。本机续传文件在交付过程中保留，未完成的后台上传会在重新启动工作台后继续。

成品位于共享的 `incoming\成品`，请求位于 `incoming\导出请求\<operatorId>`，回执位于 `results\按请求\<operatorId>\<exportId>`。默认使用交接说明中的共享，可通过启动环境 `WORKBENCH_NAS_ROOT` 指定测试共享。本机任务保留创建时的共享根目录、编号、完整计划和清单摘要。

## 1.0.2 逐套上传和本地清理

直接开始和队列开始共用同一入口。引擎持久记录一整套成品后，工作台将这些 JPG 排入上传队列，同时继续渲染后面的套。NAS 请求仍然等整批文件全部就位才提交。新批次的任务记录带有 `spoolVersion: 2`，旧任务继续使用创建时的交付方式。

- `firstSetCompletedAt`、`firstSetUploadedAt` 和 `lastSetCompletedAt` 分别记录第一套本地落盘、渲染期间首次确认一整套写入 NAS 和最后一套本地落盘的时间，使用 Unix 秒。晚于渲染阶段才上传的任务可能没有 `firstSetUploadedAt`。
- `ready` 的 `verifiedAt` 是 NAS 首次接受清单并逐图核验的 UTC 时间。工作台在同一进程首次成功发布新请求后，最多 120 秒内可采用这份核验，同时核对本批实际 Excel 和全部待删本地图的 SHA-256。超过窗口、重启、遇到已存在的请求、清理中断或缺少有效时间时，向 NAS 申请本次复核。
- 复核请求为 `incoming/导出请求/<operatorId>/<exportId>.<nonce>.verify.json`，包含 `schemaVersion: 1`、`operatorId`、`exportId`、`batchId`、`sourceDirectory`、`manifestSha256` 和 32 位小写十六进制 `nonce`。回执为 `results/按请求/<operatorId>/<exportId>/verify-<nonce>.json`。须逐项匹配身份，且 `status` 为 `verified`、`checkedCount` 等于清单总张数、`workbookSha256` 等于本批工作簿的实际哈希，`verifiedAt` 为有效 UTC 时间。
- `cleanupStatus` 依次可为 `pending`、`checking`、`waiting_verification`、`cleaning` 和 `cleaned`。界面用 `cleanedCount` 和 `cleanedAt` 展示已清理张数及完成时间。若复核超时、NAS 文件有差异或本机成品被替换，保存 `blocked` 和 `cleanupMessage`；关闭工作台时保留 `interrupted` 和逐文件清理进度。
- 本机全部待删文件核对通过后，仅释放本批任务私有 images 目录中有记录的普通 JPG。原始 PSD、印花、NAS 成品、Excel、任务计划、已封存清单和交付结果继续保留。交付完成后，可用 `POST /api/nas/retry-cleanup`（请求体含 `exportId`）申请新的复核编号。已交付 Excel 仍通过原接口打开。

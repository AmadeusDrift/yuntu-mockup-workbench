# 独立印花调整模块 Implementation Plan

> **For agentic workers:** Use subagent-driven-development for the isolated processing task and review. The user authorized implementation; intelligent background removal is explicitly deferred.

**Goal:** 在套图工作台中增加不依赖 PSD 的独立「印花调整」入口，裁切、缩放、DPI、轻度锐化及批量导出均可用。

**Architecture:** 保留现有 Electron / Python 服务和任务生命周期。抽出共享图片尺寸与编码函数；印花处理 renderer 适配现有 parallel_batch，使命名、输出校验、暂停、停止、续跑保持同一路径。界面使用独立模块和独立偏好，不修改套图参数。智能抠图、模型下载、去白底和擦除恢复画笔不在本次范围。

**Tech Stack:** Python 3.12、Pillow、NumPy、原生 JavaScript、Electron。当前目录没有 Git 元数据，因此原地修改源码并生成新版本便携包。

## 接口与行为

- 参数：`trim` 为 transparent / white / none，`padding` 为像素，`size_mode` 为 original / width / height / box，`unit` 为 px / cm / mm，`width` / `height` 为对应单位数值，`fit` 为 contain / cover / stretch，`ppi`、`quality`、`format`、`sharpen`。批量命名复用 `naming`；每张独立成款，子目录递归读取。
- 裁切保留原始像素与 alpha；white 使用独立的四边白色空白检测，只裁框，不抠除内部白底；原套图裁边行为保留。全透明图片给出明确错误。保持比例模式按裁后内容计算。
- 统一最大边 8192、总像素 3200 万；物理尺寸换算为 `round(cm / 2.54 * ppi)` 或 `round(mm / 25.4 * ppi)`。RGBA 缩放保持透明边缘；锐化只作用于颜色，不改变 alpha。
- `/api/adjust/preferences` 保存独立设置；`/api/adjust/preview` 生成独立印花预览；`/api/adjust/batch` 启动批量任务。原 `/api/control` 和 `/api/resume` 支持印花任务。
- 预览展示处理前后尺寸、实际输出尺寸、DPI、棋盘/深色/白底。参数改变标记预览过期，结果按请求编号接收。
- PNG 显示无损质量；JPG 明示透明部分以白底保存。裁边界面明确「不进行智能抠图」。

## Task 1: 共享导出处理

- [x] 新增 `workbench/core/image_export.py`：`resize_canvas(image, target, fit='contain', format='png', resample=None)`、`save_image(image, path, settings)`。
- [x] 先写真实图片测试：透明 PNG 的 alpha 与 300 DPI 回读，JPG 半透明像素合成白底，指定画布等比放入。
- [x] 替换 `engine.py` 的最终画布调整和 `parallel_batch.py` 的编码调用；保留原套图 BICUBIC 行为。

## Task 2: 印花处理与任务适配

- [x] 新增 `workbench/core/artwork_adjust.py`，处理裁切、边距、单位换算、尺寸、锐化；renderer 适配现有批量流水线。
- [x] 新增 `workbench/artwork_adjust_service.py`，提供保存、预览、批量、续跑函数；历史记录标记 `kind=adjust_batch`，预览结果 `adjust_preview` 不覆盖套图预览。
- [x] 先测试透明边裁切、白主体不被挖空、cm/mm/DPI 换算、锐化保留 alpha、无效尺寸及全透明输入。
- [x] 用真实图片测试批量 PNG、输出命名、停止续跑、设置隔离；禁止输入输出目录重叠。

## Task 3: 独立界面与集成

- [x] 新增 `workbench/web/artwork-adjust.js`、`artwork-adjust.css`；沿用软件视觉样式，在左导航添加「印花调整」。
- [x] 导入文件夹及单张预览、参数、预览、导出操作同页完成；源文件不覆盖，导出在独立批次目录。
- [x] `app.js` / `service.py` / `server.py` 接入独立偏好、路由、任务状态、暂停续跑；同一任务锁避免和套图冲突。

## Task 4: 验证与交付

- [x] 运行便携 Python 的完整 `workbench/tests/run.py`；修复新旧流程的回归。
- [x] 使用隔离数据目录运行 Electron 桌面测试：无 PSD 进入模块、预览、尺寸设置、PNG 导出、任务历史、窄窗口布局，检查浏览器控制台错误。
- [x] 更新本地版本到 0.4.4，生成便携包和安装包，更新工作区启动入口；不发布在线更新。
- [x] 记录测试结果、实际可用功能及智能抠图尚未接入这一边界。

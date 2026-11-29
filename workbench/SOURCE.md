# 界面与引擎来源

界面基础样式 `web/yuntu.css` 复用用户授权的 GitHub 私有项目 AmadeusDrift/htc-image-upload-workbench 的 `src/styles.css`，读取时 blob SHA 为 a44810fa8f53d14b03097ec9aa29ff57c23c5110。布局延续其侧栏、顶栏、蓝色主按钮、卡片、表单和提示样式，套图页面交互位于 app.js。

`core/` 基于本工作区原便携软件的六个 Python 模块，原目录保留。工作台继续使用原软件自带的 Python、Pillow、NumPy 与 PSD 解析依赖，桌面界面的本地服务监听 `127.0.0.1`。1.0.6 起支持云图上传。1.0.7 的「边套边传」使用内置的云图上传运行时和 PSD 专用账号，云端确认后在本机生成 Excel。「先套后传」只在本机出图。实现入口见 [云图导出](cloud_export.py) 和 [上传运行时构建](desktop/build-cloud.cjs)。

变暗（Darken）混合采用逐通道最小值，并通过标准 source-over 透明度合成，公式参考 [W3C Compositing and Blending](https://www.w3.org/TR/compositing-1/#blendingdarken)。去白边铺满的语义参考用户提供的《PS智能对象批量套图-V7-拱形铺满版.jsx》：裁外围透明/近白补边，等比铺满、居中裁切并保留1%出血。脚本本体不随发行版分发。

0.3.8 调整层数学实现参考随软件提供的 psd-tools 模型，保持原有依赖许可；经典渐变插值参考作者的 [Classic Gradient Interpolation](https://pastila.org/essays/classic-gradient-interpolation/) 并经本机 Photoshop 输出校准。新增混合模式采用 W3C Compositing and Blending 的分离混合/source-over 方程；线性加深/减淡采用有界通道和差。全部处理仍在本机运行。

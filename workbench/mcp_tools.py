"""Versioned JSON tool descriptions shared by the MCP entry and local API."""


def string(description=''):
    return {'type': 'string', **({'description': description} if description else {})}


def enum(*values):
    return dict(type='string', enum=list(values))


TEXT = string()
OBJECT = {'type': 'object'}
INTEGER = {'type': 'integer'}
BOOLEAN = {'type': 'boolean'}
STRINGS = {'type': 'array', 'items': TEXT}
OBJECTS = {'type': 'array', 'items': OBJECT}
SCENE = {'oneOf': [{'type': 'string'}, {'type': 'integer'}], 'description': '场景 ID 或从 0 开始的图位索引。'}
TEMPLATE = string('使用 list_templates 或 import_templates 获取的模板 ID。')
OPERATION = string('操作返回的 task_id。')
BATCH = string('提交批次后返回的 batch_id。')
PAGE = {'offset': {'type': 'integer', 'minimum': 0}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200}}


def tool(name, description, required=(), *, read=False, destructive=False, external=False, **properties):
    schema = dict(type='object', properties=properties, required=list(required), additionalProperties=False)
    return dict(name=name, description=description, inputSchema=schema,
                annotations=dict(readOnlyHint=read, destructiveHint=destructive, openWorldHint=external))


TOOLS = [
    tool('get_capabilities', '查询已连接的套图工作台、接口版本、配置目录及可用工具。', read=True),
    tool('list_templates', '分页查找本机 PSD 模板，返回模板 ID、版本哈希及兼容性。', read=True, query=TEXT, **PAGE),
    tool('get_template', '读取一个模板的图位、顺序、固定或换图模式及印花实例。', ('template_id',), read=True, template_id=TEMPLATE),
    tool('import_templates', '导入指定 PSD 或 PSB，返回供 get_operation 查询的任务 ID。', ('paths',), paths=STRINGS),
    tool('configure_template', '设置场景顺序、换图图层、固定图位或跳过。先获取模板当前的 scenes。',
         ('template_id', 'scenes'), template_id=TEMPLATE, scenes=OBJECTS),
    tool('remove_template', '从工作台模板库移除指定登记记录，原 PSD 文件保留。', ('template_id',), destructive=True, template_id=TEMPLATE),
    tool('list_artworks', '扫描印花目录和分组，按查询、排除词或明确路径分页筛选。', ('folder',), read=True,
         folder=TEXT, query=TEXT, exclude=STRINGS, skipped=STRINGS, **PAGE),
    tool('preview_template', '用指定印花渲染一个或全部场景。settings 可覆盖 fit、orientation、rotation、scale、offset_x 和 offset_y。',
         ('template_id','source'), template_id=TEMPLATE, source=TEXT, scene=SCENE, settings=OBJECT, draft=BOOLEAN),
    tool('make_overview', '生成单套全部图位或多款印花同一图位的总览。', ('template_id','sources'),
         template_id=TEMPLATE, sources=STRINGS, scene=SCENE, settings=OBJECT),
    tool('preview_next_batch', '运行中的批次保持原状态，同时生成下一批的样图或总览。', ('template_id','scenes','mode'),
         template_id=TEMPLATE, scenes=STRINGS, mode=enum('single','overview'), source=TEXT, folder=TEXT, settings=OBJECT),
    tool('read_preview', '打开工作台已生成的预览或缩略图，返回一张可直接查看的图像。', ('asset',), read=True,
         asset=string('模板或操作结果中的 /media/... 路径。')),
    tool('save_overview', '将指定总览任务生成的 JPG 保存到本机文件夹。', ('operation_id','folder'), operation_id=OPERATION, folder=TEXT),
    tool('preview_artwork_adjustment', '预览印花裁边、去白底、尺寸与 DPI 等调整。', ('source','settings'), source=TEXT, settings=OBJECT),
    tool('export_adjusted_artwork', '按印花调整设置导出一张图，保留原件。', ('source','output','settings'), source=TEXT, output=TEXT, settings=OBJECT),
    tool('batch_adjust_artworks', '按同一套印花调整参数处理文件夹。', ('input','output','settings'), input=TEXT, output=TEXT, settings=OBJECT, limit=INTEGER),
    tool('get_operation', '查询导入、预览、总览或印花调整的任务状态和产物。', read=True, operation_id=OPERATION),
    tool('control_operation', '按任务 ID 暂停、继续或停止当前独立印花调整操作。', ('operation_id','action'),
         operation_id=OPERATION, action=enum('pause','resume','stop')),
    tool('plan_batch', '读取已保存的批次清单并预检 SKU、图位、模板及输出路径，返回 plan_id。', ('manifest_path',), manifest_path=TEXT),
    tool('submit_batch', '把预检计划加入持久队列。重发时使用同一个 request_id。', ('plan_id','request_id'), external=True, plan_id=TEXT,
         request_id={'type': 'string', 'format': 'uuid'}),
    tool('get_batch', '按批次 ID 读进度和结果。轮询进度请设 summary_only=true，取成品时读分页明细。', ('batch_id',),
         read=True, batch_id=BATCH, summary_only=BOOLEAN, **PAGE),
    tool('control_batch', '暂停、继续、重试或仅重跑失败项指定生产批次。', ('batch_id','action'), external=True,
         batch_id=BATCH, action=enum('pause','continue','retry','retry_failed','start','stop')),
    tool('list_batches', '分页查看桌面共享队列和历史。', read=True, view=enum('queue','history'), **PAGE),
    tool('arrange_queue_item', '调整待处理队列的顺序，或移除指定队列记录。', ('batch_id','action'), destructive=True,
         batch_id=BATCH, action=enum('up','down','remove')),
    tool('control_queue', '明确启动整个共享队列，或在当前任务后保持暂停。', ('action',), action=enum('start','hold')),
    tool('resume_history', '从指定工作台历史记录的路径恢复中断的批次或印花调整。', ('history_path',), history_path=TEXT),
    tool('get_preferences', '读取当前工作台导出、印花调整和缓存偏好。', read=True),
    tool('save_preferences', '保存现有工作台或印花调整的全局偏好。', ('section','preferences'), section=enum('workbench','artwork'), preferences=OBJECT),
    tool('maintain_cache', '查看归档、恢复模板缓存，或管理本机缓存容量及清理。', ('action',), destructive=True,
         action=enum('limit','clean','archives','archive','restore','purge'), limit_bytes=INTEGER, key=TEXT),
    tool('get_delivery_destinations', '读取工作台当前两种导出模式：边套边传和先套后传。', read=True),
    tool('get_delivery_status', '按导出 ID 查询边套边传的云图上传状态。', ('export_id',), read=True,
         mode=enum('cloud'), export_id=TEXT),
    tool('control_delivery', '按导出 ID 暂停、继续、重试云图上传或调整等待优先级。', ('export_id','action'),
         external=True, mode=enum('cloud'), export_id=TEXT, action=enum('pause','continue','retry','prioritize')),
]

TOOL_NAMES = [entry['name'] for entry in TOOLS]

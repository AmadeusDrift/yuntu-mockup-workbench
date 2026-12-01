"""Installed Codex entry point backed by the local Workbench renderer and queue."""
import argparse
import os
import site
import sys
import threading
import time
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
vendor = Path(os.environ.get('TAOTU_MCP_VENDOR', ROOT.parent / 'mcp-vendor'))
if vendor.is_dir():
    site.addsitedir(str(vendor))

from backend_process import AUTOMATION_ROUTE, app_version, default_data_root, ensure_backend, request, updating
from mcp_tools import TOOLS


def create_mcp(data_root, version):
    import anyio
    from mcp import types
    from mcp.server import Server

    server = Server('taotu-workbench', version=version, instructions=(
        '本机套图工作台。先用 get_capabilities 确认配置目录。生产先预检，再提交，按批次 ID 查进度。'
        '导入、预览和调整会返回 task_id，请用 get_operation 查询。仅查看画面时调用 read_preview。'
        '批次导出使用边套边传（cloud）或先套后传（local）。上架使用 get_batch 返回的业务 SKU 和图位。'
        '工作台窗口和 Codex 共用队列。'
    ))
    backend = None

    @server.list_tools()
    async def list_tools():
        return [types.Tool.model_validate(tool) for tool in TOOLS]

    @server.call_tool()
    async def call_tool(name, arguments):
        nonlocal backend
        if backend is None:
            backend = await anyio.to_thread.run_sync(partial(ensure_backend, data_root, version))
        try:
            result = await anyio.to_thread.run_sync(partial(request, backend, AUTOMATION_ROUTE + name, arguments or {}, timeout=120))
        except (OSError, RuntimeError):
            # Any ambiguous write may have been accepted before the connection failed.
            # Reconnect on the next call without replaying that operation automatically.
            backend = None
            raise
        if name == 'read_preview':
            data = result.pop('data')
            return types.CallToolResult(structuredContent=result, content=[
                types.ImageContent(type='image', data=data, mimeType=result['mimeType'])
            ])
        if not isinstance(result, dict):
            return {'items': result}
        return result

    return server


def main():
    parser = argparse.ArgumentParser(description='套图工作台本机 MCP')
    parser.add_argument('--data-root', type=Path)
    args = parser.parse_args()
    try:
        import anyio
        from mcp.server.stdio import stdio_server
    except ImportError as error:
        parser.exit(1, f'套图工作台 MCP 依赖加载失败，请使用完整安装包。{error}\n')
    data_root = args.data_root.resolve() if args.data_root else default_data_root()
    if updating(data_root):
        parser.exit(1, '套图工作台正在更新，请稍后重新连接。\n')
    server = create_mcp(data_root, app_version())

    def exit_for_update():
        while not updating(data_root):
            time.sleep(.5)
        # The worker keeps production state. Release the updater's installed executable.
        os._exit(0)

    threading.Thread(target=exit_for_update, name='workbench-update-monitor', daemon=True).start()

    async def run():
        async with stdio_server() as (receive, send):
            await server.run(receive, send, server.create_initialization_options())

    anyio.run(run)


if __name__ == '__main__':
    main()

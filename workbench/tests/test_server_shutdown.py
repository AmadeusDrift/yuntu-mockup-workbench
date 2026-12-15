import inspect
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.request import ProxyHandler, build_opener

LOCAL_OPENER = build_opener(ProxyHandler({}))

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server as workbench_server


class ServerShutdownTests(unittest.TestCase):
    def _make_stub_service(self, *, busy=False):
        return SimpleNamespace(
            lock=threading.Lock(),
            control=object() if busy else None,
            shutting_down=False,
            nas=SimpleNamespace(uploading=False, cleanup_threads=set()),
            cloud=SimpleNamespace(active=False, cleanup_threads=set(), process=None, process_exit_timeout=10.0),
            root=Path(__file__).resolve().parent,
            state=lambda: {'task': {'status': 'idle'}},
            progress_state=lambda: {'task': {'status': 'stopping' if busy else 'idle'}},
            task_state=lambda: {'task': {'status': 'idle'}},
        )

    def test_finish_shutdown_default_timeout_is_180_seconds(self):
        default = inspect.signature(workbench_server.finish_shutdown).parameters['timeout'].default
        self.assertEqual(default, 180.0)

    def test_finish_shutdown_exits_immediately_when_idle(self):
        service = self._make_stub_service(busy=False)
        called = threading.Event()
        fake_server = SimpleNamespace(shutdown=called.set)
        started = time.monotonic()
        workbench_server.finish_shutdown(service, fake_server)
        elapsed = time.monotonic() - started
        self.assertTrue(called.is_set(), 'finish_shutdown must call server.shutdown()')
        self.assertLess(elapsed, 0.5, f'idle shutdown must exit immediately, took {elapsed:.3f}s')

    def test_finish_shutdown_keeps_http_alive_until_active_task_settles(self):
        service = self._make_stub_service(busy=True)
        http_server = workbench_server.create_server(service, port=0)
        serve_thread = threading.Thread(target=http_server.serve_forever, daemon=True)
        serve_thread.start()
        url = f'http://127.0.0.1:{http_server.server_port}/api/progress'
        try:
            shutdown_done = threading.Event()

            def run_shutdown():
                workbench_server.finish_shutdown(service, http_server)
                shutdown_done.set()

            shutdown_thread = threading.Thread(target=run_shutdown, daemon=True)
            shutdown_thread.start()

            # While active task is still running, HTTP server must stay reachable.
            time.sleep(0.25)
            self.assertFalse(shutdown_done.is_set(), 'HTTP server must not shut down while task is active')
            with LOCAL_OPENER.open(url, timeout=2.0) as resp:
                payload = json.loads(resp.read().decode('utf-8'))
            self.assertEqual(resp.status, 200)
            self.assertEqual(payload['task']['status'], 'stopping')

            # Once active task finishes, finish_shutdown exits promptly.
            with service.lock:
                service.control = None
            self.assertTrue(shutdown_done.wait(timeout=2.0), 'finish_shutdown must exit promptly after task clears')
            serve_thread.join(timeout=2.0)
            self.assertFalse(serve_thread.is_alive())
        finally:
            http_server.server_close()


if __name__ == '__main__':
    unittest.main()

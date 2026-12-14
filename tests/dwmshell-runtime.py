#!/usr/bin/env python3
"""Exercise the real GLib scheduler and HTTP handlers without a graphical session."""
import concurrent.futures
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.request

spec = importlib.util.spec_from_file_location(
    'dwmshell', Path(__file__).resolve().parents[1] / 'tools/dwmshell/dwmshell.py')
shell_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shell_module)
GLib = shell_module.GLib


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='dwmshell-test-')
        self.addCleanup(self.directory.cleanup)
        self.shell = shell_module.DwmShell.__new__(shell_module.DwmShell)
        self.shell.user_widgets_dir = Path(self.directory.name)
        self.shell.builtin_widgets_dir = None
        self.shell.state_dir = Path(self.directory.name)
        self.shell.widgets = {}
        self.shell.widget_dirs = {}
        self.shell._lock = threading.RLock()
        self.shell._sync_scheduled = False
        self.shell._reposition_scheduled = False
        self.shell._stopping = False
        self.shell._focus_owner_wid = None
        self.shell._prev_focus_xid = None
        self.shell.occupied = False
        self.shell.verbose = False
        self.shell.port = 0
        self.sources = []
        original_idle = GLib.idle_add

        def tracked_idle(*args, **kwargs):
            source = original_idle(*args, **kwargs)
            self.sources.append(source)
            return source

        self.idle_patch = patch.object(GLib, 'idle_add', tracked_idle)
        self.idle_patch.start()
        self.addCleanup(self.idle_patch.stop)
        self.addCleanup(self.remove_sources)

    def remove_sources(self):
        context = GLib.MainContext.default()
        for source in self.sources:
            if context.find_source_by_id(source):
                GLib.source_remove(source)

    def drain(self):
        context = GLib.MainContext.default()
        for _ in range(30):
            if not context.pending():
                return
            context.iteration(False)
        self.fail('GLib queue never became idle: a callback kept returning CONTINUE')

    def start_http(self):
        httpd = self.shell._start_http_server()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return f'http://127.0.0.1:{httpd.server_port}'

    def test_api_sync_is_one_shot(self):
        self.shell.sync_widgets = Mock(wraps=self.shell.sync_widgets)
        self.shell.api_upsert_widget('probe', {'enabled': False})
        self.drain()
        self.assertEqual(self.shell.sync_widgets.call_count, 1)
        self.shell.sync_widgets.reset_mock()
        self.shell.api_delete_widget('probe')
        self.drain()
        self.assertEqual(self.shell.sync_widgets.call_count, 1)

    def test_http_reload_is_one_shot(self):
        url = self.start_http()
        self.shell.sync_widgets = Mock(wraps=self.shell.sync_widgets)
        request = urllib.request.Request(url + '/api/reload', data=b'{}')
        with urllib.request.urlopen(request, timeout=2) as response:
            self.assertEqual(response.status, 200)
        self.drain()
        self.assertEqual(self.shell.sync_widgets.call_count, 1)

    def test_data_push_remains_one_shot_and_runs_outside_lock(self):
        calls = []

        def push(data):
            self.assertFalse(self.shell._lock._is_owned())
            calls.append(data)

        self.shell.widgets['probe'] = types.SimpleNamespace(push_data=push)
        self.assertEqual(self.shell.api_push_data('probe', {'value': 42})[0], 200)
        self.drain()
        self.assertEqual(calls, [{'value': 42}])

    def test_concurrent_requests_before_dispatch_coalesce(self):
        self.shell.sync_widgets = Mock()
        barrier = threading.Barrier(16)

        def schedule(_):
            barrier.wait(timeout=2)
            self.shell.schedule_sync()

        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(schedule, range(16)))
        self.drain()
        self.shell.sync_widgets.assert_called_once()
        self.assertEqual(len(self.sources), 1)
        self.assertFalse(self.shell._sync_scheduled)

    def test_write_during_sync_schedules_another_pass(self):
        original = self.shell.sync_widgets
        calls = []

        def sync():
            calls.append(True)
            if len(calls) == 1:
                # A real API write arrives while the GTK thread is synchronizing.
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    result = pool.submit(self.shell.api_upsert_widget, 'probe', {'enabled': False})
                    self.assertEqual(result.result(timeout=2)[0], 200)
            original()

        self.shell.sync_widgets = sync
        self.shell.schedule_sync()
        self.drain()
        self.assertEqual(len(calls), 2)
        self.assertFalse(self.shell._sync_scheduled)

    def test_periodic_sync_repeats_and_shutdown_stops_it(self):
        self.shell.sync_widgets = Mock()
        self.assertEqual(self.shell._on_periodic_sync(), GLib.SOURCE_CONTINUE)
        self.assertEqual(self.shell._on_periodic_sync(), GLib.SOURCE_CONTINUE)
        self.assertEqual(self.shell.sync_widgets.call_count, 2)
        self.shell._stopping = True
        self.assertEqual(self.shell._on_periodic_sync(), GLib.SOURCE_REMOVE)
        self.shell.schedule_sync()
        self.drain()
        self.assertEqual(self.shell.sync_widgets.call_count, 2)

    def test_run_registers_seconds_timer_and_x11_fault_conditions(self):
        self.shell.sync_widgets = Mock()
        self.shell.xdisp = Mock()
        self.shell.xdisp.fileno.return_value = 42
        with patch.object(GLib, 'io_add_watch') as watch, \
             patch.object(GLib, 'timeout_add_seconds') as timer, \
             patch.object(GLib, 'unix_signal_add'), \
             patch.object(shell_module.Gtk, 'main'):
            self.shell.run()
        timer.assert_called_once_with(3, self.shell._on_periodic_sync)
        watch.assert_called_once_with(
            42, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR | GLib.IO_NVAL, self.shell._on_x_event)

    def test_shutdown_discards_pending_sync(self):
        self.shell.sync_widgets = Mock()
        self.shell.httpd = Mock()
        self.shell.xdisp = Mock()
        self.shell.schedule_sync()
        self.shell.shutdown()
        self.drain()
        self.shell.sync_widgets.assert_not_called()
        self.assertFalse(self.shell._sync_scheduled)
        self.shell.httpd.shutdown.assert_called_once()
        self.shell.shutdown()
        self.shell.httpd.shutdown.assert_called_once()

    def test_snapshot_has_no_mutable_references_to_widget_state(self):
        self.shell.widgets['probe'] = types.SimpleNamespace(
            xid=123, widget_dir=Path('/tmp/probe'), meta={'title': 'original'}, data={'items': [1]})
        snapshot = self.shell.snapshot_widgets()
        with self.shell._lock:
            self.shell.widgets['probe'].meta['title'] = 'updated'
            self.shell.widgets['probe'].data['items'].append(2)
        self.assertEqual(snapshot['probe']['meta']['title'], 'original')
        self.assertEqual(snapshot['probe']['data']['items'], [1])

    def test_html_bridge_and_health_read_registry_under_lock(self):
        folder = self.shell.user_widgets_dir / 'probe'
        folder.mkdir()
        (folder / 'index.html').write_text('<html><head></head></html>')
        self.shell.widget_dirs['probe'] = folder

        def bridge():
            self.assertTrue(self.shell._lock._is_owned())
            return '<script>test_bridge</script>'

        self.shell.widgets['probe'] = types.SimpleNamespace(bridge_script_html=bridge)
        url = self.start_http()
        with urllib.request.urlopen(url + '/api/health', timeout=2) as response:
            self.assertEqual(json.load(response)['widgets'], ['probe'])
        with urllib.request.urlopen(url + '/w/probe/index.html', timeout=2) as response:
            self.assertIn(b'<head><script>test_bridge</script>', response.read())

    def test_widgets_snapshot_is_consistent_during_update(self):
        entered = threading.Event()
        release = threading.Event()
        writer_started = threading.Event()
        writer_done = threading.Event()

        class Widget:
            xid = 123
            widget_dir = Path('/tmp/probe')
            data = {'generation': 1}

            @property
            def meta(self):
                value = {'generation': 1}
                entered.set()
                if not release.wait(timeout=2):
                    raise TimeoutError('reader was not released')
                return value

        widget = Widget()
        self.shell.widgets['probe'] = widget
        url = self.start_http()

        def read():
            with urllib.request.urlopen(url + '/api/widgets', timeout=3) as response:
                return json.load(response)

        def write():
            writer_started.set()
            with self.shell._lock:
                widget.data = {'generation': 2}
            writer_done.set()

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            reader = pool.submit(read)
            try:
                self.assertTrue(entered.wait(timeout=2))
                writer = pool.submit(write)
                self.assertTrue(writer_started.wait(timeout=2))
                self.assertFalse(writer_done.wait(timeout=.05), 'HTTP snapshot released its lock too early')
            finally:
                release.set()
            result = reader.result(timeout=3)['probe']
            writer.result(timeout=2)
        self.assertEqual(result['meta']['generation'], result['data']['generation'])

    def test_gtk_lifecycle_runs_outside_registry_lock(self):
        shell = self.shell
        folder = shell.user_widgets_dir / 'probe'
        folder.mkdir()
        (folder / 'widget.json').write_text('{"enabled": true}')
        (folder / 'index.html').write_text('<html><head></head></html>')
        events = []
        test = self

        class Widget:
            def __init__(self, owner, wid, widget_dir, meta, signature):
                test.assertFalse(owner._lock._is_owned())
                self.wid, self.widget_dir, self.meta = wid, widget_dir, meta
                self.signature, self.data, self.xid = signature, {}, 123
                events.append('create')

            def reload_content(self):
                test.assertFalse(shell._lock._is_owned())
                test.assertIs(shell.widgets[self.wid], self)
                events.append('load')

            def apply_geometry(self, meta):
                test.assertFalse(shell._lock._is_owned())

            def destroy(self):
                test.assertFalse(shell._lock._is_owned())
                events.append('destroy')

        with patch.object(shell_module, 'WidgetInstance', Widget):
            self.assertIsNone(shell.sync_widgets())
            (folder / 'index.html').write_text('<html><head></head><body>updated</body></html>')
            shell.sync_widgets()
            (folder / 'widget.json').write_text('{"enabled": false}')
            shell.sync_widgets()
        self.assertEqual(events, ['create', 'load', 'load', 'destroy'])
        self.assertEqual(shell.widgets, {})

    def test_x11_error_conditions_remove_watch_without_reading(self):
        self.shell.xdisp = Mock()
        for condition in (GLib.IO_HUP, GLib.IO_ERR, GLib.IO_NVAL, GLib.IO_IN | GLib.IO_HUP):
            with self.subTest(condition=condition):
                self.assertEqual(self.shell._on_x_event(0, condition), GLib.SOURCE_REMOVE)
        self.shell.xdisp.pending_events.assert_not_called()

    def test_x11_read_disconnect_removes_watch(self):
        self.shell.xdisp = Mock()
        self.shell.xdisp.pending_events.side_effect = shell_module.xerror.ConnectionClosedError('test')
        self.assertEqual(self.shell._on_x_event(0, GLib.IO_IN), GLib.SOURCE_REMOVE)

    def test_x11_active_window_updates_run_gtk_outside_lock(self):
        self.shell.atom_active = 123
        self.shell.xdisp = Mock()
        self.shell.xdisp.pending_events.side_effect = [1, 0]
        self.shell.xdisp.next_event.return_value = types.SimpleNamespace(
            type=shell_module.X.PropertyNotify, atom=123)
        self.shell.xroot = Mock()
        self.shell.xroot.get_full_property.return_value = types.SimpleNamespace(value=[456])
        calls = []

        def occupied(value):
            self.assertFalse(self.shell._lock._is_owned())
            calls.append(value)

        self.shell.widgets['probe'] = types.SimpleNamespace(set_occupied=occupied)
        self.assertEqual(self.shell._on_x_event(0, GLib.IO_IN), GLib.SOURCE_CONTINUE)
        self.assertEqual(calls, [True])

    def test_x11_query_disconnect_removes_watch(self):
        self.shell.atom_active = 123
        event = types.SimpleNamespace(type=shell_module.X.PropertyNotify, atom=123)
        self.shell.xdisp = Mock()
        self.shell.xdisp.pending_events.side_effect = [1, 0]
        self.shell.xdisp.next_event.return_value = event
        self.shell.xroot = Mock()
        self.shell.xroot.get_full_property.side_effect = shell_module.xerror.ConnectionClosedError('test')
        self.assertEqual(self.shell._on_x_event(0, GLib.IO_IN), GLib.SOURCE_REMOVE)

    def test_dependency_directories_do_not_trigger_hot_reload(self):
        root = self.shell.user_widgets_dir
        (root / 'index.html').write_text('widget')
        for name in ('.git', 'node_modules'):
            (root / name).mkdir()
            (root / name / 'large-file').write_text('dependency')
        self.assertEqual([name for name, *_ in shell_module._dir_signature(root)], ['index.html'])

    def test_x11_eof_disconnect_removes_watch(self):
        self.shell.xdisp = Mock()
        self.shell.xdisp.pending_events.side_effect = EOFError('eof')
        self.assertEqual(self.shell._on_x_event(0, GLib.IO_IN), GLib.SOURCE_REMOVE)

    def test_upsert_rejects_entry_path_traversal(self):
        self.shell.sync_widgets = Mock()
        for bad_entry in ('../escape.html', 'sub/../../escape.html', '..\\escape.html', '', '/'):
            with self.subTest(entry=bad_entry):
                status, body = self.shell.api_upsert_widget(
                    'probe', {'entry': bad_entry, 'html': '<h1>bad</h1>'})
                self.assertEqual(status, 400)
                self.assertIn('error', body)
        self.assertFalse((self.shell.user_widgets_dir / 'escape.html').exists())
        self.assertFalse((self.shell.user_widgets_dir / 'probe').exists())
        self.drain()
        self.shell.sync_widgets.assert_not_called()

    def test_todo_proxy_uses_bearer_header_and_explicit_done(self):
        state = {'server_date': '2026-12-04', 'window': {'title': '待办'}, 'tasks': []}
        cases = [('GET', '/state', None, state, 200),
                 ('POST', '/tasks', {'title': '练琴', 'due_date': '2026-12-04'}, {'id': 7}, 201),
                 ('PATCH', '/tasks/7', {'done': False}, {'id': 7, 'done': False}, 200)]
        for method, route, payload, result, code in cases:
            with self.subTest(method=method):
                response = Mock(status=code)
                response.read.return_value = json.dumps(result).encode()
                opener = Mock()
                opener.open.return_value.__enter__ = Mock(return_value=response)
                opener.open.return_value.__exit__ = Mock(return_value=False)
                with patch.object(shell_module, 'load_env_value', return_value='private-token'), \
                     patch.object(urllib.request, 'build_opener', return_value=opener):
                    self.assertEqual(self.shell.todo_request(method, route, payload), (code, result))
                request = opener.open.call_args.args[0]
                self.assertEqual(request.full_url, 'https://todo.xunzhang.top/device/v1' + route)
                self.assertEqual(request.get_header('Authorization'), 'Bearer private-token')
                self.assertEqual(request.method, method)
                self.assertNotIn('private-token', request.full_url)
                self.assertEqual(json.loads(request.data) if request.data else None, payload)

    def test_todo_proxy_errors_never_echo_credentials_or_upstream_body(self):
        for error, expected in [
            (urllib.error.HTTPError('private-token', 401, 'private-token', {}, None), 401),
            (urllib.error.HTTPError('private-token', 302, 'redirect', {}, None), 502),
            (urllib.error.URLError('private-token'), 502),
        ]:
            with self.subTest(error=error), \
                 patch.object(shell_module, 'load_env_value', return_value='private-token'), \
                 patch.object(urllib.request, 'build_opener') as opener:
                opener.return_value.open.side_effect = error
                code, data = self.shell.todo_request('GET', '/state')
                self.assertEqual(code, expected)
                self.assertNotIn('private-token', json.dumps(data))

    def test_todo_rejects_invalid_or_unsupported_writes_before_network(self):
        cases = [('PATCH', '/tasks/7', {'done': 'false'}),
                 ('PATCH', '/tasks/7', {'done': True, 'title': '不允许修改'}),
                 ('PATCH', '/tasks/7/../../settings', {'done': True}),
                 ('PATCH', '/tasks/１２', {'done': True}),
                 ('POST', '/tasks', {'title': ' ', 'due_date': '2026-12-04'}),
                 ('POST', '/tasks', ['title']),
                 ('DELETE', '/tasks/7', None), ('GET', '/settings', None)]
        with patch.object(urllib.request, 'build_opener') as opener:
            for method, route, payload in cases:
                with self.subTest(method=method, route=route, payload=payload):
                    self.assertIn(self.shell.todo_request(method, route, payload)[0], (400, 404))
            opener.assert_not_called()

    def test_todo_missing_token_and_invalid_state(self):
        with patch.object(shell_module, 'load_env_value', return_value=''):
            self.assertEqual(self.shell.todo_request('GET', '/state')[0], 503)
        response = Mock(status=200)
        response.read.return_value = b'{"tasks": []}'
        with patch.object(shell_module, 'load_env_value', return_value='private-token'), \
             patch.object(urllib.request, 'build_opener') as opener:
            opener.return_value.open.return_value.__enter__ = Mock(return_value=response)
            opener.return_value.open.return_value.__exit__ = Mock(return_value=False)
            self.assertEqual(self.shell.todo_request('GET', '/state')[0], 502)

    def test_todo_http_routes_and_cross_origin_write_guard(self):
        url = self.start_http()
        self.shell.todo_request = Mock(return_value=(200, {'tasks': []}))
        for method, route, payload, upstream in [
            ('GET', '/state', None, ('GET', '/state')),
            ('POST', '/tasks', {'title': '练琴', 'due_date': '2026-12-04'}, ('POST', '/tasks')),
            ('PATCH', '/tasks/7', {'done': True}, ('PATCH', '/tasks/7')),
        ]:
            request = urllib.request.Request(
                url + '/api/todo' + route, method=method,
                data=json.dumps(payload).encode() if payload else None,
                headers={'Content-Type': 'application/json', 'Origin': url})
            with urllib.request.urlopen(request, timeout=2) as response:
                self.assertEqual(json.load(response), {'tasks': []})
            self.shell.todo_request.assert_called_with(*upstream, *([payload] if payload else []))
        self.shell.todo_request.reset_mock()
        for headers in [
            {'Content-Type': 'application/json', 'Origin': 'https://untrusted.example'},
            {'Content-Type': 'text/plain'},
            {'Content-Type': 'application/json', 'Host': 'untrusted.example'},
        ]:
            for method, route in [('POST', '/tasks'), ('PATCH', '/tasks/7')]:
                with self.subTest(headers=headers, method=method):
                    request = urllib.request.Request(url + '/api/todo' + route, method=method,
                                                     data=b'{}', headers=headers)
                    with self.assertRaises(urllib.error.HTTPError) as error:
                        urllib.request.urlopen(request, timeout=2)
                    self.assertEqual(error.exception.code, 403)
        self.shell.todo_request.assert_not_called()

    def test_todo_reads_local_private_file_with_env_precedence(self):
        private = self.shell.state_dir / '.todo-private.properties'
        private.write_text('# device credential\nTODO_TOKEN=file-token\n')
        with patch.dict(shell_module.os.environ, {}, clear=True), \
             patch.object(shell_module, 'REPO_ROOT', self.shell.state_dir), \
             patch.object(Path, 'home', return_value=self.shell.state_dir), \
             patch.object(Path, 'cwd', return_value=self.shell.state_dir):
            self.assertEqual(shell_module.load_env_value('TODO_TOKEN', (private,)), 'file-token')
            with patch.dict(shell_module.os.environ, {'TODO_TOKEN': 'env-token'}):
                self.assertEqual(shell_module.load_env_value('TODO_TOKEN', (private,)), 'env-token')

    def test_screen_geometry_reposition_coalesces_and_runs_outside_lock(self):
        applied = []

        def apply_geo(meta):
            self.assertFalse(self.shell._lock._is_owned())
            applied.append(meta)

        self.shell.widgets['todo'] = types.SimpleNamespace(
            meta={'x': -24, 'y': 48, 'width': 290, 'height': 240},
            apply_geometry=apply_geo,
        )
        self.shell._on_screen_geometry_changed()
        self.shell._on_screen_geometry_changed()
        self.assertEqual(len(self.sources), 1)
        self.drain()
        self.assertEqual(len(applied), 1)
        self.assertFalse(self.shell._reposition_scheduled)
        self.shell._stopping = True
        self.shell._on_screen_geometry_changed()
        self.drain()
        self.assertEqual(len(applied), 1)

    def test_keyboard_focus_acquire_restore_and_guards(self):
        self.shell.atom_active = 10
        self.shell.xroot = Mock(id=1)
        self.shell.xroot.get_full_property.return_value = types.SimpleNamespace(value=[200])
        self.shell.xdisp = Mock()
        self.shell.xdisp.create_resource_object.side_effect = lambda _t, xid: types.SimpleNamespace(id=xid)
        inst = types.SimpleNamespace(wid='todo', xid=300, _keyboard_focused=False)
        self.shell.widgets['todo'] = inst

        # Acquire moves focus to widget and remembers previous active window.
        self.shell.acquire_widget_focus(inst)
        self.assertEqual(self.shell._focus_owner_wid, 'todo')
        self.assertEqual(self.shell._prev_focus_xid, 200)
        self.assertTrue(inst._keyboard_focused)
        self.assertEqual(self.shell.xdisp.set_input_focus.call_args.args[0].id, 300)

        # Release while widget still holds focus restores previous onscreen window.
        self.shell.xdisp.set_input_focus.reset_mock()
        self.shell.xdisp.get_input_focus.return_value = types.SimpleNamespace(
            focus=types.SimpleNamespace(id=300))
        with patch.object(self.shell, '_is_focusable_onscreen', side_effect=lambda xid: xid == 200):
            self.shell.release_widget_focus(inst, restore=True)
        self.assertIsNone(self.shell._focus_owner_wid)
        self.assertFalse(inst._keyboard_focused)
        self.assertEqual(self.shell.xdisp.set_input_focus.call_args.args[0].id, 200)

        # Release when focus already moved elsewhere must not steal focus back.
        self.shell.acquire_widget_focus(inst)
        self.shell.xdisp.set_input_focus.reset_mock()
        self.shell.xdisp.get_input_focus.return_value = types.SimpleNamespace(
            focus=types.SimpleNamespace(id=999))
        self.shell.release_widget_focus(inst, restore=True)
        self.shell.xdisp.set_input_focus.assert_not_called()

        # Release when previous window is gone/offscreen falls back to PointerRoot.
        self.shell.acquire_widget_focus(inst)
        self.shell.xdisp.set_input_focus.reset_mock()
        self.shell.xdisp.get_input_focus.return_value = types.SimpleNamespace(
            focus=types.SimpleNamespace(id=300))
        with patch.object(self.shell, '_is_focusable_onscreen', return_value=False):
            self.shell.release_widget_focus(inst, restore=True)
        self.assertEqual(self.shell.xdisp.set_input_focus.call_args.args[0], shell_module.X.PointerRoot)

    def test_active_window_change_releases_widget_focus_without_stealing(self):
        self.shell.atom_active = 123
        self.shell.xdisp = Mock()
        self.shell.xdisp.pending_events.side_effect = [1, 0]
        self.shell.xdisp.next_event.return_value = types.SimpleNamespace(
            type=shell_module.X.PropertyNotify, atom=123)
        self.shell.xroot = Mock(id=1)
        self.shell.xroot.get_full_property.return_value = types.SimpleNamespace(value=[456])
        inst = types.SimpleNamespace(wid='todo', xid=300, _keyboard_focused=True, set_occupied=Mock())
        self.shell.widgets['todo'] = inst
        self.shell._focus_owner_wid = 'todo'
        self.shell._prev_focus_xid = 200
        self.assertEqual(self.shell._on_x_event(0, shell_module.GLib.IO_IN), shell_module.GLib.SOURCE_CONTINUE)
        self.assertIsNone(self.shell._focus_owner_wid)
        self.assertFalse(inst._keyboard_focused)
        self.shell.xdisp.set_input_focus.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)

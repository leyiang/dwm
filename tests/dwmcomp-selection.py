#!/usr/bin/env python3
"""Check compositor discovery and ownership on an isolated Xvfb display.

Requires Xvfb and python3-xlib. Does not access the user's desktop.
Run after `make dwmcomp`, or pass a compositor binary as the first argument.
"""

import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time

from Xlib import X, display


def wait_for(predicate, message):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.02)
    raise AssertionError(message)


def check(binary):
    processes = []
    connection = None
    read_fd, write_fd = os.pipe()
    with tempfile.TemporaryFile() as log:
        try:
            server = subprocess.Popen(
                ['Xvfb', '-displayfd', str(write_fd), '-screen', '0', '640x480x24',
                 '-nolisten', 'tcp'], pass_fds=(write_fd,), stdout=log, stderr=log)
            processes.append(server)
            os.close(write_fd)
            write_fd = None
            assert select.select([read_fd], [], [], 5)[0], 'Xvfb did not start'
            number = os.read(read_fd, 32).decode().strip()
            assert number.isdigit(), 'Xvfb did not return a display number'
            env = dict(os.environ, DISPLAY=':' + number)
            connection = display.Display(env['DISPLAY'])
            root = connection.screen().root
            root.change_attributes(event_mask=X.StructureNotifyMask)
            standard = connection.intern_atom('_NET_WM_CM_S0')
            private = connection.intern_atom('_DWM_COMP_S0')
            manager = connection.intern_atom('MANAGER')
            connection.sync()

            def start():
                process = subprocess.Popen([binary], env=env, stdout=log, stderr=log)
                processes.append(process)
                return process

            def owner(atom):
                window = connection.get_selection_owner(atom)
                return window.id if window else 0

            compositor = start()
            current = wait_for(lambda: owner(private), 'private selection was not registered')
            assert owner(standard) == current, (
                'Chrome cannot discover compositor: _NET_WM_CM_S0 has no matching owner')

            def announced():
                while connection.pending_events():
                    event = connection.next_event()
                    if (event.type == X.ClientMessage and event.client_type == manager
                            and event.data[0] == 32 and event.data[1][1] == standard
                            and event.data[1][2] == current):
                        assert event.data[1][0] != X.CurrentTime, 'missing server timestamp'
                        return True
                return False

            wait_for(announced, 'standard MANAGER announcement was not received')
            print('PASS: standard and private selections share an owner; MANAGER announced')

            duplicate = start()
            assert duplicate.wait(timeout=5) != 0, 'duplicate compositor was accepted'
            assert owner(standard) == current and owner(private) == current
            assert compositor.poll() is None, 'existing compositor was disturbed'
            print('PASS: duplicate startup preserves the running compositor')

            compositor.terminate()
            assert compositor.wait(timeout=5) == 0
            assert owner(standard) == 0 and owner(private) == 0
            print('PASS: normal exit releases both selections')

            # A different compositor's standard selection must not be stolen.
            replacement = root.create_window(-1, -1, 1, 1, 0, X.CopyFromParent,
                                             X.InputOnly, X.CopyFromParent)
            replacement.set_selection_owner(standard, X.CurrentTime)
            connection.sync()
            blocked = start()
            assert blocked.wait(timeout=5) != 0, 'existing standard owner was replaced'
            assert owner(standard) == replacement.id and owner(private) == 0
            connection.create_resource_object('window', X.NONE).set_selection_owner(
                standard, X.CurrentTime)
            connection.sync()

            compositor = start()
            wait_for(lambda: owner(standard), 'compositor did not restart')
            replacement.set_selection_owner(standard, X.CurrentTime)
            connection.sync()
            assert compositor.wait(timeout=5) == 0, 'selection loss did not stop compositor'
            assert owner(standard) == replacement.id and owner(private) == 0
            print('PASS: existing owner is respected; selection loss preserves the successor')
        except Exception:
            log.seek(0)
            print(log.read().decode(errors='replace'), file=sys.stderr)
            raise
        finally:
            if connection is not None:
                connection.close()
            for process in reversed(processes):
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
            os.close(read_fd)
            if write_fd is not None:
                os.close(write_fd)


if __name__ == '__main__':
    binary = (sys.argv[1] if len(sys.argv) > 1 else
              str(Path(__file__).resolve().parents[1] / 'tools/dwmcomp'))
    check(binary)

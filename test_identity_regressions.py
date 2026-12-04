"""Target-pinning regressions. All UI, native, clipboard and capture calls are fake.

Run with ``python -B -m unittest -v test_identity_regressions``. The real
server paths and real WindowTargeter logic are exercised on in-memory windows.
"""
from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import threading
from functools import lru_cache
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

# The server sets process DPI awareness during import. Suppress that call too;
# no test opens a desktop, window, clipboard, or the server's worker thread.
with patch.object(ctypes.windll.user32, "SetProcessDpiAwarenessContext", Mock(), create=True):
    import control_server as server

from window_target import WindowIdentity, WindowTargetError, WindowTargeter


ORIGINAL = WindowIdentity(42, 100, "OriginalClass")


class FakeWindowBackend:
    def __init__(self):
        self.current = {ORIGINAL.handle: ORIGINAL}

    def identity(self, handle):
        if handle not in self.current:
            raise WindowTargetError("window_not_found", "Window is gone")
        return self.current[handle]

    def metadata(self, identity):
        return {"process_name": "editor.exe", "native_visible": True,
                "native_enabled": True, "minimized": False,
                "maximized": False, "foreground": True}

    def recycle(self, identity):
        self.current = {identity.handle: identity}


class FakeUIA:
    def __init__(self, backend):
        self.backend = backend
        self.observations = []
        self.actions = []
        self.after_action = None

    def windows(self):
        return [{"handle": ident.handle, "process_id": ident.process_id,
                 "class_name": ident.class_name, "title": "Document",
                 "visible": True, "enabled": True}
                for ident in self.backend.current.values()]

    def observe(self, handle=None, max_elements=80):
        self.observations.append(handle)
        return {"window": {"handle": handle}, "truncated": False, "incomplete": False,
                "elements": [{"id": "element-1", "name": "Save", "role": "Button",
                              "actionable": True}]}

    def act(self, element_id, action, value=None, should_cancel=None):
        self.actions.append((element_id, action, value))
        if self.after_action:
            self.after_action()
        return {"ok": True}


def payload(response):
    return json.loads(response[0])


@lru_cache(maxsize=1)
def independent_server_epochs():
    """Import two servers with deterministic entropy and a fully fake desktop."""
    script = r"""
import json
import secrets
import sys
from contextlib import ExitStack
from unittest.mock import Mock, patch
with patch.object(secrets, "randbits", return_value=int(sys.argv[1])) as entropy:
    import test_identity_regressions as tests
    entropy.assert_any_call(32)
server = tests.server
backend = tests.FakeWindowBackend()
uia = tests.FakeUIA(backend)
window_capture = Mock(side_effect=AssertionError('unexpected window capture'))
desktop_capture = Mock(side_effect=AssertionError('unexpected desktop capture'))
clipboard = Mock()
with ExitStack() as stack:
    for obj, name, value in (
        (server, '_uia', uia),
        (server, '_targeter', tests.WindowTargeter(backend)),
        (server, '_foreground_window', Mock(return_value=42)),
        (server, '_virtual_screen', Mock(return_value={'left': 0, 'top': 0, 'width': 800, 'height': 600})),
        (server, 'capture_window', window_capture),
        (server.ImageGrab, 'grab', desktop_capture),
        (server, '_clipboard', clipboard),
    ):
        stack.enter_context(patch.object(obj, name, value))
    seed = server._snapshot_id
    first, _ = server._snapshot(window_handle=42, screenshot=False)
    second, _ = server._snapshot(window_handle=42, screenshot=False)
    assert first['target']['handle'] == second['target']['handle'] == 42
    assert not uia.actions and not clipboard.mock_calls
    window_capture.assert_not_called()
    desktop_capture.assert_not_called()
    print(json.dumps({'seed': seed, 'first': first['snapshot_id'], 'second': second['snapshot_id']}))
"""
    processes = []
    for epoch in (0x12345678, 0x12345679):
        result = subprocess.run(
            [sys.executable, '-B', '-c', script, str(epoch)], cwd=str(Path(__file__).resolve().parent),
            check=True, capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        processes.append(json.loads(result.stdout))
    return tuple(processes)


class IdentityRegressions(unittest.TestCase):
    def setUp(self):
        self.backend = FakeWindowBackend()
        self.uia = FakeUIA(self.backend)
        self.targeter = WindowTargeter(self.backend)
        self.capture = Mock(side_effect=AssertionError("unexpected window capture"))
        self.desktop_capture = Mock(side_effect=AssertionError("unexpected desktop capture"))
        self.mouse = Mock()
        self.keyboard = Mock()
        self.clipboard = Mock()
        self.type_text = Mock()
        self.press_key = Mock()
        patches = [
            patch.object(server, "_uia", self.uia),
            patch.object(server, "_targeter", self.targeter),
            patch.object(server, "_desktop_thread_id", threading.get_ident()),
            patch.object(server, "_last_snapshot", None),
            patch.object(server, "_snapshot_id", 0),
            patch.object(server, "_foreground_window", return_value=42),
            patch.object(server, "_virtual_screen", return_value={"left": 0, "top": 0, "width": 800, "height": 600}),
            patch.object(server, "_point_on_monitor", return_value=True),
            patch.object(server, "_point_on_window", return_value=True),
            patch.object(server, "capture_window", self.capture),
            patch.object(server.ImageGrab, "grab", self.desktop_capture),
            patch.object(server, "mouse", self.mouse),
            patch.object(server, "keyboard", self.keyboard),
            patch.object(server, "_clipboard", self.clipboard),
            patch.object(server, "_type_text", self.type_text),
            patch.object(server, "_press_key", self.press_key),
            patch.object(server.time, "sleep"),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def observe(self, *, mode="window", by_title=False):
        kwargs = {"window_title": "Document", "process_name": "editor.exe"} if by_title else {"window_handle": 42}
        result = payload(server.observe(screenshot=False, capture_mode=mode, **kwargs))["observation"]
        self.assertEqual(result["target"]["handle"], 42)
        self.assertEqual(server._last_snapshot["target_identity"], ORIGINAL)
        self.assertEqual(self.uia.observations, [42])
        return result["snapshot_id"]

    def assert_no_input_or_capture(self):
        self.assertEqual(self.uia.actions, [])
        self.capture.assert_not_called()
        self.desktop_capture.assert_not_called()
        self.mouse.assert_not_called()
        self.assertEqual(self.mouse.mock_calls, [])
        self.assertEqual(self.keyboard.mock_calls, [])
        self.assertEqual(self.clipboard.mock_calls, [])
        self.type_text.assert_not_called()
        self.press_key.assert_not_called()

    def assert_failed_observation(self, observation, *, expected_observations=1):
        self.assertIsNone(observation["target"])
        self.assertIsNone(observation["accessibility"])
        self.assertIn("target_error", observation)
        self.assertEqual(observation["image"]["status"], "error")
        self.assertEqual(self.uia.observations, [42] * expected_observations)
        self.assertIsNone(server._last_snapshot["target_identity"])

    def test_refresh_rejects_recycled_pid_or_class_in_both_capture_modes(self):
        for changed in (WindowIdentity(42, 200, "OriginalClass"),
                        WindowIdentity(42, 100, "ReplacementClass")):
            for mode in ("window", "desktop"):
                with self.subTest(changed=changed, mode=mode):
                    self.backend.current = {42: ORIGINAL}
                    self.uia.observations.clear()
                    self.observe(mode=mode, by_title=True)
                    previous = dict(server._last_snapshot)
                    self.backend.recycle(changed)
                    state, image = server._refresh(previous, True)
                    self.assertIsNone(image)
                    self.assertEqual(state["target_error"]["code"], "stale_window")
                    self.assert_failed_observation(state)
                    self.assert_no_input_or_capture()

    def test_refresh_wont_follow_same_title_and_process_to_new_handle(self):
        self.observe(by_title=True)
        previous = dict(server._last_snapshot)
        self.backend.recycle(WindowIdentity(99, 100, "OriginalClass"))
        state, image = server._refresh(previous, True)
        self.assertIsNone(image)
        self.assertEqual(state["target_error"]["code"], "stale_window")
        self.assert_failed_observation(state)
        self.assert_no_input_or_capture()

    def test_refresh_rejects_resolver_replacement_even_if_original_still_exists(self):
        self.observe(by_title=True)
        previous = dict(server._last_snapshot)
        other = WindowIdentity(99, 200, "ReplacementClass")
        self.backend.current[99] = other
        # Simulate a buggy/racing resolver while the captured original is still valid.
        self.targeter.resolve = Mock(return_value=({"handle": 99}, other))
        state, image = server._refresh(previous, True)
        self.targeter.resolve.assert_called_once()
        self.assertIsNone(image)
        self.assert_failed_observation(state)
        self.assert_no_input_or_capture()

    def test_stale_act_does_not_send_input_or_refresh_capture(self):
        for action, kwargs in (("invoke", {"element_id": "element-1"}),
                               ("click", {"x": 10, "y": 10, "coordinate_space": "screen"}),
                               ("type", {"text": "safe"}), ("key", {"key": "ENTER"})):
            with self.subTest(action=action):
                self.backend.current = {42: ORIGINAL}
                self.uia.observations.clear()
                sid = self.observe()
                self.backend.recycle(WindowIdentity(42, 200, "OriginalClass"))
                result = payload(server.act(sid, action, screenshot=True, **kwargs))
                self.assertEqual(result["action_result"]["status"], "error")
                self.assert_failed_observation(result["observation"])
                self.assert_no_input_or_capture()

    def test_stale_snapshot_error_cannot_refresh_to_replacement(self):
        sid = self.observe(by_title=True)
        self.backend.recycle(WindowIdentity(42, 200, "OriginalClass"))
        result = payload(server.act(sid + 1, "invoke", element_id="element-1", screenshot=True))
        self.assertEqual(result["action_result"]["status"], "error")
        self.assertIn("Stale", result["action_result"]["error"])
        self.assert_failed_observation(result["observation"])
        self.assert_no_input_or_capture()

    def test_refresh_without_captured_identity_cannot_select_replacement(self):
        self.observe(by_title=True)
        previous = dict(server._last_snapshot)
        previous["target_identity"] = None
        self.backend.recycle(WindowIdentity(42, 200, "OriginalClass"))
        state, image = server._refresh(previous, True)
        self.assertIsNone(image)
        self.assert_failed_observation(state)
        with self.assertRaises(ValueError):
            server.batch(state["snapshot_id"], [{"action": "invoke", "selector": {"name": "Save"}}], screenshot=True)
        self.assert_no_input_or_capture()

    def test_batch_rejects_recycled_target_before_first_step(self):
        for mode in ("window", "desktop"):
            for step in ({"action": "invoke", "selector": {"name": "Save"}},
                         {"action": "click", "x": 10, "y": 10, "coordinate_space": "screen"}):
                with self.subTest(mode=mode, step=step):
                    self.backend.current = {42: ORIGINAL}
                    self.uia.observations.clear()
                    sid = self.observe(mode=mode, by_title=True)
                    self.backend.recycle(WindowIdentity(42, 100, "ReplacementClass"))
                    result = payload(server.batch(sid, [step], screenshot=True))["batch_result"]
                    self.assertEqual(result["status"], "error")
                    self.assertEqual(result["completed"], 0)
                    self.assert_failed_observation(result["observation"])
                    self.assert_no_input_or_capture()

    def test_batch_stops_after_first_action_if_target_recycled(self):
        sid = self.observe(by_title=True)
        self.uia.after_action = lambda: self.backend.recycle(WindowIdentity(42, 200, "OriginalClass"))
        steps = [{"action": "invoke", "selector": {"name": "Save"}},
                 {"action": "invoke", "selector": {"name": "Save"}}]
        result = payload(server.batch(sid, steps, screenshot=True))["batch_result"]
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["failed_step"], 1)
        self.assertEqual(self.uia.actions, [("element-1", "invoke", None)])
        self.assert_failed_observation(result["observation"], expected_observations=2)
        self.capture.assert_not_called()
        self.desktop_capture.assert_not_called()
        self.assertEqual(self.mouse.mock_calls, [])
        self.assertEqual(self.keyboard.mock_calls, [])
        self.assertEqual(self.clipboard.mock_calls, [])

    def test_independent_server_epochs_seed_distinct_snapshot_sequences(self):
        old, new = independent_server_epochs()
        for process in (old, new):
            with self.subTest(process=process):
                seed = process["seed"]
                self.assertIsInstance(seed, int)
                self.assertGreaterEqual(seed, 0)
                self.assertLess(seed, 1 << 52)
                self.assertEqual(seed & ((1 << 20) - 1), 0)
                self.assertEqual(process["first"], seed + 1)
                self.assertEqual(process["second"], seed + 2)
        self.assertEqual(old["seed"], 0x12345678 << 20)
        self.assertEqual(new["seed"], 0x12345679 << 20)
        self.assertNotEqual(old["seed"], new["seed"])
        self.assertNotEqual(old["first"], new["first"])

    def previous_server_snapshot(self):
        old, new = independent_server_epochs()
        # Recreate the new process's state using its independently generated
        # epoch and the same fake target/UIA backends as the other tests.
        server._snapshot_id = new["seed"]
        current_id = self.observe()
        self.assertEqual(current_id, new["first"])
        return old["first"]

    def test_previous_process_snapshot_id_cannot_act(self):
        previous_id = self.previous_server_snapshot()
        result = payload(server.act(previous_id, "invoke", element_id="element-1", screenshot=False))
        self.assertEqual(result["action_result"]["status"], "error")
        self.assertIn("Stale", result["action_result"]["error"])
        self.assertNotEqual(result["observation"]["snapshot_id"], previous_id)
        self.assert_no_input_or_capture()

    def test_previous_process_snapshot_id_cannot_start_batch(self):
        previous_id = self.previous_server_snapshot()
        with self.assertRaisesRegex(ValueError, "Stale snapshot_id"):
            server.batch(previous_id, [{"action": "invoke", "selector": {"name": "Save"}}], screenshot=True)
        self.assert_no_input_or_capture()

    def previous_server_snapshot_after_4096(self):
        old, new = independent_server_epochs()
        # The deterministic epochs are adjacent. A snapshot beyond 4096
        # must remain distinct from the next process's first snapshot.
        server._snapshot_id = old["seed"]
        for _ in range(4097):
            previous, _ = server._snapshot(window_handle=42, screenshot=False)
        previous_id = previous["snapshot_id"]
        server._last_snapshot = None
        server._snapshot_id = new["seed"]
        self.uia.observations.clear()
        current_id = self.observe()
        self.assertNotEqual(previous_id, current_id)
        return previous_id

    def test_previous_process_snapshot_after_4096_cannot_act(self):
        previous_id = self.previous_server_snapshot_after_4096()
        result = payload(server.act(previous_id, "invoke", element_id="element-1", screenshot=False))
        self.assertEqual(result["action_result"]["status"], "error")
        self.assertIn("Stale", result["action_result"]["error"])
        self.assert_no_input_or_capture()

    def test_previous_process_snapshot_after_4096_cannot_start_batch(self):
        previous_id = self.previous_server_snapshot_after_4096()
        with self.assertRaisesRegex(ValueError, "Stale snapshot_id"):
            server.batch(previous_id, [{"action": "invoke", "selector": {"name": "Save"}}], screenshot=False)
        self.assert_no_input_or_capture()

    def exhausted_snapshot(self):
        old, _ = independent_server_epochs()
        maximum = (1 << 20) - 1
        # Fast-forward near the boundary; this is still an actual observation.
        server._snapshot_id = old["seed"] + maximum - 1
        last_id = self.observe()
        self.assertEqual(last_id, old["seed"] + maximum)
        return last_id

    def test_snapshot_exhaustion_fails_before_observation_or_capture(self):
        self.exhausted_snapshot()
        for _ in range(2):
            with self.assertRaises((ValueError, RuntimeError)):
                server._snapshot(window_handle=42, screenshot=True)
        self.assertEqual(self.uia.observations, [42])
        self.assert_no_input_or_capture()

    def test_last_allowed_id_is_distinct_from_next_epochs_first(self):
        previous_id = self.exhausted_snapshot()
        _, new = independent_server_epochs()
        server._snapshot_id = new["seed"]
        server._last_snapshot = None
        self.uia.observations.clear()
        current_id = self.observe()
        self.assertEqual(current_id, new["first"])
        self.assertLess(previous_id, current_id)
        result = payload(server.act(previous_id, "invoke", element_id="element-1", screenshot=False))
        self.assertEqual(result["action_result"]["status"], "error")
        self.assertIn("Stale", result["action_result"]["error"])
        self.assert_no_input_or_capture()

    def test_action_at_snapshot_exhaustion_fails_closed(self):
        last_id = self.exhausted_snapshot()
        try:
            result = payload(server.act(last_id, "invoke", element_id="element-1", screenshot=False))
        except (ValueError, RuntimeError):
            result = None
        self.assert_no_input_or_capture()
        if result is not None:
            self.assertEqual(result["action_result"]["status"], "error")

    def test_batch_at_snapshot_exhaustion_fails_closed(self):
        last_id = self.exhausted_snapshot()
        try:
            result = payload(server.batch(last_id, [{"action": "invoke", "selector": {"name": "Save"}}], screenshot=False))
        except (ValueError, RuntimeError):
            result = None
        self.assert_no_input_or_capture()
        if result is not None:
            self.assertEqual(result["batch_result"]["status"], "error")
            self.assertEqual(result["batch_result"]["completed"], 0)

    def test_stable_target_can_complete_batch(self):
        sid = self.observe()
        result = payload(server.batch(sid, [{"action": "invoke", "selector": {"name": "Save"}}]))["batch_result"]
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["completed"], 1)
        self.assertEqual(self.uia.actions, [("element-1", "invoke", None)])
        self.assertEqual(server._last_snapshot["target_identity"], ORIGINAL)
        self.capture.assert_not_called()
        self.desktop_capture.assert_not_called()
        self.assertEqual(self.clipboard.mock_calls, [])


if __name__ == "__main__":
    unittest.main()

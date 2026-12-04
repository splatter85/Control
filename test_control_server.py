"""Local tests. No clicks, keystrokes, or screenshots of the real desktop."""

from __future__ import annotations

import json
import ctypes
import importlib.util
import sys
import threading
import types
import unittest
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image as PILImage
import mcp.server.fastmcp

from window_target import WindowIdentity


def _synthetic_server():
    """Import a private server copy without DPI or COM initialization."""
    spec = importlib.util.spec_from_file_location(
        "_synthetic_control_server", Path(__file__).with_name("control_server.py")
    )
    module = importlib.util.module_from_spec(spec)
    fake_comtypes = types.ModuleType("comtypes")
    fake_comtypes.CoInitializeEx = Mock(side_effect=AssertionError("unexpected COM initialization"))
    fake_comtypes.COINIT_MULTITHREADED = 0
    fake_windll = types.SimpleNamespace(user32=types.SimpleNamespace(
        SetProcessDpiAwarenessContext=Mock(return_value=1)
    ))
    with patch.dict(sys.modules, {"comtypes": fake_comtypes}), \
         patch.object(ctypes, "windll", fake_windll, create=True):
        spec.loader.exec_module(module)
    # The production executor is lazy. Retire it without ever starting its
    # COM/pywinauto initializer; a poison executor catches missing fixtures.
    module._desktop_executor.shutdown(wait=True)
    module._desktop_executor = Mock(spec=ThreadPoolExecutor)
    module._desktop_executor.submit.side_effect = AssertionError("missing synthetic desktop fixture")
    module._adapter_executor.shutdown(wait=True)
    module._adapter_executor = Mock(spec=ThreadPoolExecutor)
    module._adapter_executor.submit.side_effect = AssertionError("missing synthetic adapter fixture")
    module._initialize_uia_thread = Mock(side_effect=AssertionError("unexpected UIA initializer"))
    module._synthetic_comtypes = fake_comtypes
    return module


server = _synthetic_server()


def install_synthetic_desktop(test):
    """Use a real single worker for ordering/cancellation, but no initializer."""
    stack = ExitStack()
    test.addCleanup(stack.close)
    guards = []
    def check_guards():
        for guard in guards:
            guard.assert_not_called()
    test.addCleanup(check_guards)
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="synthetic-desktop")
    test.addCleanup(executor.shutdown, wait=True, cancel_futures=True)
    adapters = ThreadPoolExecutor(max_workers=2, thread_name_prefix="synthetic-adapter")
    test.addCleanup(adapters.shutdown, wait=True, cancel_futures=True)
    stack.enter_context(patch.object(server, "_desktop_executor", executor))
    stack.enter_context(patch.object(server, "_adapter_executor", adapters))
    stack.enter_context(patch.object(server, "_desktop_thread_id", None))
    stack.enter_context(patch.object(server, "_last_snapshot", None))
    stack.enter_context(patch.object(server, "_snapshot_id", 0))

    def forbidden(label):
        call = Mock(side_effect=AssertionError("unexpected desktop access: " + label))
        guards.append(call)
        return call

    native_access = forbidden("ctypes.windll")
    class NoNativeLibraries:
        def __getattr__(self, name):
            return native_access(name)
    stack.enter_context(patch.object(ctypes, "windll", NoNativeLibraries(), create=True))
    stack.enter_context(patch.object(ctypes, "WinDLL", forbidden("ctypes.WinDLL"), create=True))
    fake_pywinauto = types.ModuleType("pywinauto")
    fake_pywinauto.__getattr__ = forbidden("pywinauto import")
    stack.enter_context(patch.dict(sys.modules, {
        "comtypes": server._synthetic_comtypes, "pywinauto": fake_pywinauto,
    }))
    for name in ("_foreground_window", "_virtual_screen", "_point_on_monitor", "_point_on_window"):
        stack.enter_context(patch.object(server, name, forbidden(name)))
    stack.enter_context(patch.object(server, "_uia", types.SimpleNamespace(**{
        name: forbidden("UIA." + name) for name in ("windows", "observe", "act", "read_text")
    })))
    stack.enter_context(patch.object(server, "_targeter", types.SimpleNamespace(**{
        name: forbidden("targeter." + name) for name in ("enrich", "resolve", "revalidate")
    })))

    mouse = types.SimpleNamespace(**{
        name: forbidden("mouse." + name)
        for name in ("click", "double_click", "right_click", "scroll")
    })
    keyboard = types.SimpleNamespace(
        KeyAction=forbidden("keyboard.KeyAction"),
        VirtualKeyAction=forbidden("keyboard.VirtualKeyAction"),
        send_keys=forbidden("keyboard.send_keys"),
        parse_keys=forbidden("keyboard.parse_keys"),
        CODES={"ENTER": 13, "TAB": 9},
    )
    stack.enter_context(patch.object(server, "mouse", mouse))
    stack.enter_context(patch.object(server, "keyboard", keyboard))
    stack.enter_context(patch.object(server, "capture_window", forbidden("capture_window")))
    stack.enter_context(patch.object(server.ImageGrab, "grab", forbidden("ImageGrab.grab")))
    # Guard other optional integrations even if a future test calls them by mistake.
    clipboard = types.SimpleNamespace(
        read_text=forbidden("clipboard.read_text"),
        write_text=forbidden("clipboard.write_text"),
    )
    stack.enter_context(patch.object(server, "_clipboard", clipboard))
    stack.enter_context(patch.object(server, "GraphMailbox", forbidden("GraphMailbox")))
    stack.enter_context(patch.object(server, "_outlook", types.SimpleNamespace(
        inbox=forbidden("Outlook.inbox")
    )))
    stack.enter_context(patch.object(server, "_edge", types.SimpleNamespace(**{
        name: forbidden("edge." + name)
        for name in ("start", "navigate", "page_title", "text", "click", "set_value", "close")
    })))
    guards.extend((server._initialize_uia_thread, server._synthetic_comtypes.CoInitializeEx))
    return executor


class FakeUIA:
    def __init__(self) -> None:
        self.action_result = {"ok": True}
        self.actions = []

    def windows(self):
        return [{"handle": 42, "title": "Test", "visible": True},
                {"handle": 99, "title": "Other", "visible": True}]

    def observe(self, handle=None, max_elements=80):
        return {"window": {"handle": handle or 42}, "elements": [{"id": "current:1"}]}

    def act(self, element_id, action, value=None, should_cancel=None):
        self.actions.append((element_id, action, value))
        return self.action_result


class FakeTargeter:
    def enrich(self, records):
        return list(records)

    def resolve(self, records, *, handle=None, title=None, process=None):
        record = next((r for r in records if r["handle"] == handle), None)
        if record is None:
            raise ValueError("not found")
        return record, WindowIdentity(handle, 123, "TestWindow")

    def revalidate(self, identity):
        return identity


def response(items):
    return json.loads(items[0])


class ControlServerTests(unittest.TestCase):
    def setUp(self):
        install_synthetic_desktop(self)
        self.fake = FakeUIA()
        self.patches = [
            patch.object(server, "_uia", self.fake),
            patch.object(server, "_targeter", FakeTargeter()),
            patch.object(server, "_foreground_window", return_value=42),
            patch.object(
                server,
                "_virtual_screen",
                return_value={"left": -1000, "top": -500, "width": 2000, "height": 1000},
            ),
            patch.object(server, "_point_on_monitor", return_value=True),
            patch.object(server, "_point_on_window", return_value=True),
            patch.object(server.time, "sleep"),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def test_observe_returns_json_and_optional_image_together(self):
        with patch.object(server.ImageGrab, "grab", return_value=PILImage.new("RGB", (20, 10))):
            items = server.observe(capture_mode="desktop")
        self.assertEqual(len(items), 2)
        self.assertEqual(response(items)["observation"]["snapshot_id"], 1)
        self.assertEqual(items[1].to_image_content().mimeType, "image/jpeg")
        self.assertEqual(len(server.observe(screenshot=False)), 1)

    def test_click_converts_negative_virtual_screen_origin(self):
        with patch.object(server.ImageGrab, "grab", return_value=PILImage.new("RGB", (2000, 1000))):
            snapshot = response(server.observe(capture_mode="desktop"))["observation"]["snapshot_id"]
            with patch.object(server.mouse, "click") as click:
                items = server.act(snapshot, "click", x=1050, y=600, screenshot=False)
        click.assert_called_once_with(coords=(50, 100))
        result = response(items)
        self.assertEqual(result["action_result"]["status"], "input_sent")
        self.assertEqual(result["observation"]["snapshot_id"], snapshot + 1)

    def test_outside_screen_and_monitor_gap_do_not_click(self):
        snapshot = response(server.observe(screenshot=False))["observation"]["snapshot_id"]
        with patch.object(server.mouse, "click") as click:
            result = response(server.act(snapshot, "click", x=2001, y=1, coordinate_space="screen", screenshot=False))
            click.assert_not_called()
        self.assertEqual(result["action_result"]["status"], "error")
        self.assertIn("outside", result["action_result"]["error"])
        snapshot = result["observation"]["snapshot_id"]
        with patch.object(server, "_point_on_monitor", return_value=False):
            result = response(server.act(snapshot, "click", x=1, y=1, coordinate_space="screen", screenshot=False))
        self.assertIn("gap", result["action_result"]["error"])

    def test_stale_snapshot_does_not_act_and_returns_new_observation(self):
        snapshot = response(server.observe(screenshot=False))["observation"]["snapshot_id"]
        response(server.observe(screenshot=False))
        with patch.object(server.mouse, "click") as click:
            result = response(server.act(snapshot, "click", x=2, y=2, screenshot=False))
            click.assert_not_called()
        self.assertEqual(result["action_result"]["status"], "error")
        self.assertIn("no action was sent", result["action_result"]["error"])
        self.assertEqual(result["observation"]["snapshot_id"], snapshot + 2)

    def test_typing_rejects_changed_foreground(self):
        snapshot = response(server.observe(screenshot=False))["observation"]["snapshot_id"]
        with patch.object(server, "_foreground_window", return_value=99):
            with patch.object(server, "_type_text") as typing:
                result = response(server.act(snapshot, "type", text="example", screenshot=False))
                typing.assert_not_called()
        self.assertEqual(result["action_result"]["status"], "error")
        self.assertIn("foreground window changed", result["action_result"]["error"])

    def test_click_rejects_changed_foreground(self):
        snapshot = response(server.observe(screenshot=False))["observation"]["snapshot_id"]
        with patch.object(server, "_foreground_window", return_value=99):
            with patch.object(server.mouse, "click") as click:
                result = response(server.act(snapshot, "click", x=1, y=1, coordinate_space="screen", screenshot=False))
                click.assert_not_called()
        self.assertEqual(result["action_result"]["status"], "error")
        self.assertIn("foreground window changed", result["action_result"]["error"])

    def test_click_rejects_a_different_inspected_window(self):
        snapshot = response(server.observe(window_handle=99, screenshot=False))["observation"]["snapshot_id"]
        with patch.object(server.mouse, "click") as click:
            result = response(server.act(snapshot, "click", x=1, y=1, screenshot=False))
            click.assert_not_called()
        self.assertEqual(result["action_result"]["status"], "error")
        self.assertIn("not foreground", result["action_result"]["error"])

    def test_click_rejects_an_occluded_point(self):
        snapshot = response(server.observe(screenshot=False))["observation"]["snapshot_id"]
        with patch.object(server, "_point_on_window", return_value=False):
            with patch.object(server.mouse, "click") as click:
                result = response(server.act(snapshot, "click", x=1, y=1, coordinate_space="screen", screenshot=False))
                click.assert_not_called()
        self.assertIn("not on the foreground window", result["action_result"]["error"])

    def test_desktop_calls_use_one_uia_thread(self):
        threads = []
        original = self.fake.observe

        def record(*args, **kwargs):
            threads.append(threading.get_ident())
            return original(*args, **kwargs)

        self.fake.observe = record
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: server.observe(screenshot=False), range(6)))
        self.assertEqual(len(threads), 6)
        self.assertEqual(len(set(threads)), 1)
        self.assertNotEqual(threads[0], threading.get_ident())

    def test_unmocked_capture_is_guarded(self):
        capture_guard = server.capture_window
        with self.assertRaisesRegex(AssertionError, "unexpected desktop access"):
            capture_guard(42)
        capture_guard.assert_called_once_with(42)
        # The deliberate probe should not trip the fixture's cleanup assertion.
        capture_guard.reset_mock()

    def test_accessibility_failure_is_not_reported_as_success(self):
        snapshot = response(server.observe(screenshot=False))["observation"]["snapshot_id"]
        self.fake.action_result = {
            "ok": False,
            "error": {"code": "unsupported_action", "message": "Unsupported UIA pattern"},
        }
        result = response(server.act(snapshot, "invoke", element_id="current:1", screenshot=False))
        self.assertEqual(result["action_result"]["status"], "error")
        self.assertIn("Unsupported UIA pattern", result["action_result"]["error"])
        self.assertEqual(self.fake.actions, [("current:1", "invoke", None)])

    def test_literal_text_does_not_parse_special_key_syntax(self):
        calls = []

        class FakeKey:
            def __init__(self, value):
                self.value = value

            def run(self):
                calls.append(self.value)

        with patch.object(server.keyboard, "KeyAction", FakeKey):
            server._type_text("+^%{}")
        self.assertEqual(calls, list("+^%{}"))

    def test_unicode_surrogate_pair_uses_two_utf16_units(self):
        calls = []

        class FakeKey:
            def __init__(self, value):
                self.value = value

            def run(self):
                calls.append(ord(self.value))

        with patch.object(server.keyboard, "KeyAction", FakeKey):
            server._type_text("\U0001f600")
        self.assertEqual(calls, [0xD83D, 0xDE00])

    def test_key_rejects_unintended_special_syntax(self):
        events = []
        class FakeAction:
            def __init__(self, key, down=True, up=True):
                self.key, self.down, self.up = key, down, up
            def run(self):
                events.append((self.key, self.down, self.up))

        action = FakeAction("a")
        with patch.object(server.keyboard, "parse_keys", return_value=[action]) as parse:
            server._press_key("CTRL+A")
            parse.assert_called_once_with("^a")
            self.assertEqual(events, [("a", True, False), ("a", False, True)])
            with self.assertRaises(ValueError):
                server._press_key("CTRL+{DELETE}")
            parse.assert_called_once()


if __name__ == "__main__":
    unittest.main()

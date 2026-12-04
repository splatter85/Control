"""Integration tests with synthetic windows and adapters; no real desktop I/O."""
import asyncio
import json
import threading
import os
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from test_control_server import install_synthetic_desktop, server
from window_capture import CaptureResult
from window_target import WindowIdentity, WindowTargetError


def unpack(items):
    return json.loads(items[0])


class FakeTarget:
    def __init__(self):
        self.valid = True
        self.identity = WindowIdentity(42, 123, "Test")

    def enrich(self, records):
        return list(records)

    def resolve(self, records, **selectors):
        return records[0], self.identity

    def revalidate(self, identity):
        if not self.valid:
            raise WindowTargetError("stale_window", "stale")
        return identity


class FakeUIA:
    def __init__(self):
        self.actions = []
        self.reads = []
        self.value = "example"

    def windows(self):
        return [{"handle": 42, "title": "Test", "visible": True}]

    def observe(self, handle=None, max_elements=80):
        return {"window": {"handle": 42}, "elements": [
            {"id": "test:1", "name": "Field", "role": "Edit", "is_password": False,
             "actionable": True, "visible": True, "enabled": True},
            {"id": "test:2", "name": "Secret", "role": "Edit", "is_password": True,
             "actionable": True, "visible": True, "enabled": True},
        ], "incomplete": False, "truncated": False}

    def act(self, element_id, action, value=None, should_cancel=None):
        self.actions.append((element_id, action, value))
        return {"ok": True}

    def read_text(self, element_id, max_length):
        self.reads.append(element_id)
        return {"ok": True, "text": self.value[:max_length], "source": "value",
                "truncated": len(self.value) > max_length}


class ServerFeatures(unittest.TestCase):
    def setUp(self):
        install_synthetic_desktop(self)
        self.uia = FakeUIA()
        self.target = FakeTarget()
        self.clipboard = Mock()
        self.clipboard.read_text.return_value = {"text": "example", "character_count": 7}
        self.clipboard.write_text.return_value = {"character_count": 7}
        self.patches = [
            patch.object(server, "_uia", self.uia),
            patch.object(server, "_targeter", self.target),
            patch.object(server, "_clipboard", self.clipboard),
            patch.object(server, "_foreground_window", return_value=42),
            patch.object(server, "_virtual_screen", return_value={
                "left": 0, "top": 0, "width": 500, "height": 500}),
            patch.object(server, "_point_on_monitor", return_value=True),
            patch.object(server, "_point_on_window", return_value=True),
            patch.object(server.time, "sleep"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def observe(self):
        return unpack(server.observe(screenshot=False))["observation"]

    def test_window_capture_is_default_and_never_falls_back_to_desktop(self):
        capture = CaptureResult("ok", Image.new("RGB", (30, 20)), 30, 20, (10, 15))
        with patch.object(server, "capture_window", return_value=capture) as window:
            with patch.object(server.ImageGrab, "grab") as desktop:
                items = server.observe()
        window.assert_called_once_with(42)
        desktop.assert_not_called()
        self.assertEqual(unpack(items)["observation"]["image"]["origin"], [10, 15])
        self.assertEqual(len(items), 2)

        failure = CaptureResult("error", code="minimized", message="minimized")
        with patch.object(server, "capture_window", return_value=failure):
            with patch.object(server.ImageGrab, "grab") as desktop:
                items = server.observe()
        desktop.assert_not_called()
        self.assertEqual(len(items), 1)
        self.assertEqual(unpack(items)["observation"]["image"]["code"], "minimized")

    def test_window_image_coordinates_map_to_screen(self):
        capture = CaptureResult("ok", Image.new("RGB", (30, 20)), 30, 20, (10, 15))
        with patch.object(server, "capture_window", return_value=capture):
            snapshot = unpack(server.observe())["observation"]["snapshot_id"]
        with patch.object(server.mouse, "click") as click:
            result = unpack(server.act(snapshot, "click", x=2, y=3, screenshot=False))
        click.assert_called_once_with(coords=(12, 18))
        self.assertEqual(result["action_result"]["method"], "physical_foreground")

    def test_stale_target_and_background_only_block_input(self):
        snapshot = self.observe()["snapshot_id"]
        with patch.object(server.mouse, "click") as click:
            result = unpack(server.act(snapshot, "click", x=1, y=1,
                                       coordinate_space="screen", screenshot=False,
                                       background_only=True))
            click.assert_not_called()
        self.assertEqual(result["action_result"]["status"], "error")
        snapshot = result["observation"]["snapshot_id"]
        self.target.valid = False
        result = unpack(server.act(snapshot, "invoke", element_id="test:1", screenshot=False))
        self.assertEqual(result["action_result"]["status"], "error")
        self.assertEqual(self.uia.actions, [])

    def test_enhanced_action_and_explicit_read_search(self):
        state = self.observe()
        read = unpack(server.read_text(state["snapshot_id"], "test:1"))
        self.assertEqual(read["read_result"]["text"], "example")
        found = unpack(server.find_text(state["snapshot_id"], "AMP"))
        self.assertEqual(found["search_result"]["matches"][0]["element_id"], "test:1")
        self.assertNotIn("test:2", self.uia.reads)
        result = unpack(server.act(state["snapshot_id"], "set_range_value",
                                   element_id="test:1", number=4, screenshot=False,
                                   background_only=True))
        self.assertEqual(self.uia.actions, [("test:1", "set_range_value", 4)])
        self.assertEqual(result["action_result"]["method"], "uia_no_physical_input")
        self.assertFalse(result["action_result"]["foreground_changed"])

    def test_clipboard_only_reads_or_writes_on_explicit_call(self):
        self.observe()
        self.clipboard.read_text.assert_not_called()
        result = unpack(server.clipboard("read"))
        self.assertEqual(result["clipboard_result"]["text"], "example")
        result = unpack(server.clipboard("write", text="example"))
        self.assertEqual(result["clipboard_result"]["status"], "completed")
        self.assertNotIn("text", result["clipboard_result"])

    def test_wait_and_batch_use_same_fresh_observations(self):
        self.observe()
        result = unpack(server.wait("element", {"name": "Field"}, timeout=0))
        self.assertEqual(result["wait_result"]["status"], "matched")
        batch = unpack(server.batch(result["wait_result"]["observation"]["snapshot_id"], [{"action": "toggle", "selector": {"name": "Field"}}],
                                    background_only=True))
        self.assertEqual(batch["batch_result"]["status"], "completed")
        self.assertEqual(self.uia.actions[-1][1], "toggle")

    def test_wait_change_rejects_incomplete_observation(self):
        state = self.observe()
        server._last_snapshot["observation"]["accessibility"]["incomplete"] = True
        with self.assertRaises(ValueError):
            server.wait("change", {}, timeout=0)

    def test_find_text_reports_failed_revalidation(self):
        state = self.observe()
        self.target.valid = False
        result = unpack(server.find_text(state["snapshot_id"], "example"))
        self.assertEqual(result["search_result"]["status"], "error")
        self.assertEqual(self.uia.reads, [])

    def test_mcp_dispatch_does_not_block_event_loop(self):
        entered = threading.Event()
        release = threading.Event()
        original = self.uia.observe
        def slow(*args, **kwargs):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test timed out")
            return original(*args, **kwargs)
        async def exercise():
            with patch.object(self.uia, "observe", side_effect=slow):
                task = asyncio.create_task(server.mcp._tool_manager.get_tool("observe").fn(screenshot=False))
                try:
                    await asyncio.wait_for(asyncio.to_thread(entered.wait, 1), 1.5)
                    self.assertTrue(entered.is_set())
                    await asyncio.wait_for(asyncio.sleep(.01), .2)
                    self.assertFalse(task.done())
                finally:
                    release.set()
                await task
        asyncio.run(exercise())

    def test_cancelled_queued_mcp_call_does_not_run(self):
        entered = threading.Event()
        release = threading.Event()
        def occupy():
            entered.set()
            release.wait(2)
        async def exercise():
            blocker = server._desktop_executor.submit(occupy)
            try:
                await asyncio.wait_for(asyncio.to_thread(entered.wait, 1), 1.5)
                with patch.object(self.uia, "windows", wraps=self.uia.windows) as windows:
                    with patch.object(server._desktop_executor, "submit",
                                      wraps=server._desktop_executor.submit) as submit:
                        task = asyncio.create_task(server.mcp._tool_manager.get_tool("observe").fn(screenshot=False))
                        await asyncio.sleep(0)  # dispatch has submitted before its first await
                        submit.assert_called_once()
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    release.set()
                    await asyncio.wrap_future(blocker)
                    await asyncio.wrap_future(server._desktop_executor.submit(lambda: None))
                    windows.assert_not_called()
            finally:
                release.set()
        asyncio.run(exercise())

    def test_batch_rejects_stale_snapshot_without_actions(self):
        first = self.observe()["snapshot_id"]
        self.observe()
        with self.assertRaisesRegex(ValueError, "Stale"):
            server.batch(first, [{"action": "toggle", "selector": {"name": "Field"}}])
        self.assertEqual(self.uia.actions, [])

    def test_refresh_does_not_adopt_recycled_identity_or_capture(self):
        self.observe()
        previous = dict(server._last_snapshot)
        self.target.identity = WindowIdentity(42, 999, "Replacement")
        with patch.object(server, "capture_window") as capture:
            state, image = server._refresh(previous, True)
        capture.assert_not_called()
        self.assertIsNone(image)
        self.assertIsNone(state["target"])
        self.assertIn("target_error", state)

    def test_search_when_accessibility_unavailable_is_error(self):
        state = self.observe()
        server._last_snapshot["accessibility_available"] = False
        result = unpack(server.find_text(state["snapshot_id"], "example"))
        self.assertEqual(result["search_result"]["status"], "error")

    def test_mouse_checks_original_identity_when_focus_changes(self):
        state = self.observe()
        foreground = [42]
        def hit(x, y, target):
            self.assertEqual(target, 42)
            foreground[0] = 99
            return True
        with patch.object(server, "_foreground_window", side_effect=lambda: foreground[0]), \
             patch.object(server, "_point_on_window", side_effect=hit), \
             patch.object(server.mouse, "click") as click:
            result = unpack(server.act(state["snapshot_id"], "click", x=1, y=1,
                                       coordinate_space="screen", screenshot=False))
        click.assert_not_called()
        self.assertEqual(result["action_result"]["status"], "error")

    def test_typing_stops_when_foreground_changes_mid_text(self):
        state = self.observe()
        foreground = [42]
        sent = []
        class Key:
            def __init__(self, value): self.value = value
            def run(self):
                sent.append(self.value)
                foreground[0] = 99
        with patch.object(server, "_foreground_window", side_effect=lambda: foreground[0]), \
             patch.object(server.keyboard, "KeyAction", Key):
            result = unpack(server.act(state["snapshot_id"], "type", text="abc", screenshot=False))
        self.assertEqual(sent, ["a"])
        self.assertEqual(result["action_result"]["status"], "error")
        self.assertIn("partially", result["action_result"]["warning"])

    def test_graph_mutations_fail_before_access_without_confirmation(self):
        with patch.object(server, "GraphMailbox") as graph:
            result = unpack(server.graph_mail("send_draft", message_id="id"))
        graph.assert_not_called()
        self.assertEqual(result["status"], "error")

    def test_edge_session_is_explicit_and_configured(self):
        fake = Mock()
        with patch.object(server, "_edge", fake):
            with patch.dict(os.environ, {"WINDOWS_CONTROL_EDGEDRIVER": r"C:\driver.exe"}):
                result = unpack(server.edge_browser("start"))
                fake.start.assert_called_once_with(r"C:\driver.exe")
                self.assertEqual(result["status"], "completed")
                server.edge_browser("click", selector="#button")
                fake.click.assert_called_once_with("#button")


if __name__ == "__main__":
    unittest.main()

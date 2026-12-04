"""Mock-only MCP dispatch isolation; no real desktop or external services."""

import asyncio
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import control_server as server


class AdapterIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_mail_adapters_run_while_desktop_worker_is_occupied(self):
        entered = threading.Event()
        release = threading.Event()
        thread_ids = {}

        def occupy_desktop():
            thread_ids["desktop"] = threading.get_ident()
            entered.set()
            if not release.wait(15):
                raise RuntimeError("test did not release the desktop worker")

        def graph_list(*, limit):
            thread_ids["graph"] = threading.get_ident()
            return [{"id": "fake-graph"}]

        def outlook_list(*, limit):
            thread_ids["outlook"] = threading.get_ident()
            return [{"entry_id": "fake-outlook"}]

        mailbox = Mock()
        mailbox.list_inbox.side_effect = graph_list
        outlook = Mock()
        outlook.inbox.side_effect = outlook_list
        desktop_identity = -12345

        # Replace the real desktop executor with one whose worker does no UIA.
        # Patch both adapters, and fail closed on accidental network/process use.
        with ThreadPoolExecutor(max_workers=1) as desktop, \
                patch.object(server, "_desktop_executor", desktop), \
                patch.object(server, "_desktop_thread_id", desktop_identity), \
                patch.object(server, "_snapshot", return_value=({"synthetic": True}, None)) as snapshot, \
                patch.object(server, "_outlook", outlook), \
                patch.object(server, "GraphMailbox", return_value=mailbox) as graph, \
                patch("socket.socket.connect", side_effect=AssertionError("network forbidden")), \
                patch("subprocess.Popen", side_effect=AssertionError("process launch forbidden")):
            blocker = desktop.submit(occupy_desktop)
            desktop_call = None
            try:
                started = await asyncio.wait_for(asyncio.to_thread(entered.wait, 3), 4)
                self.assertTrue(started, "desktop worker did not start")

                desktop_call = asyncio.create_task(
                    server.mcp._tool_manager.get_tool("observe").fn(screenshot=False)
                )
                await asyncio.sleep(0)
                self.assertFalse(desktop_call.done())
                snapshot.assert_not_called()

                graph_call = server.mcp._tool_manager.get_tool("graph_mail").fn(
                    operation="list_inbox", limit=2
                )
                outlook_call = server.mcp._tool_manager.get_tool("outlook_inbox").fn(limit=3)
                graph_result, outlook_result = await asyncio.wait_for(
                    asyncio.gather(graph_call, outlook_call), timeout=3
                )

                self.assertEqual(json.loads(graph_result[0]),
                                 {"status": "completed", "result": [{"id": "fake-graph"}]})
                self.assertEqual(json.loads(outlook_result[0]),
                                 {"status": "completed", "messages": [{"entry_id": "fake-outlook"}]})
                graph.assert_called_once()
                mailbox.list_inbox.assert_called_once_with(limit=2)
                outlook.inbox.assert_called_once_with(limit=3)
                self.assertNotEqual(thread_ids["desktop"], thread_ids["graph"])
                self.assertNotEqual(thread_ids["desktop"], thread_ids["outlook"])
                self.assertEqual(server._desktop_thread_id, desktop_identity)
                self.assertFalse(desktop_call.done(), "desktop work ran while its worker was occupied")
                snapshot.assert_not_called()
            finally:
                release.set()
                await asyncio.wait_for(asyncio.wrap_future(blocker), 3)
                if desktop_call is not None:
                    await asyncio.wait_for(desktop_call, 3)


if __name__ == "__main__":
    unittest.main()

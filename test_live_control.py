"""End-to-end test with a disposable native Windows form and an MCP client.

Opens a visible test window, sends input only to that window, and closes it.
Screenshots returned by the server are checked in memory, never saved here.
Run from the project folder with: .venv\\Scripts\\python.exe test_live_control.py
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import json
import pathlib
import queue
import subprocess
import sys
import threading

# Match the server and test window before querying screen coordinates.
ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))

import win32con
import win32gui
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image

ROOT = pathlib.Path(__file__).resolve().parent

# This GUI is its own process; no app-specific server, pipe or control API is
# used for actions. stdout is only a test oracle for the resulting submission.
FORM = r"""
import ctypes
import json
import win32api
import win32con
import win32gui
ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
edit = 0
def callback(hwnd, msg, wparam, lparam):
    if msg == win32con.WM_APP + 1:
        return ctypes.windll.user32.AllowSetForegroundWindow(wparam)
    if msg == win32con.WM_APP + 2:
        return ctypes.windll.user32.SetForegroundWindow(hwnd)
    if msg == win32con.WM_APP + 3:
        print(json.dumps({"event": "inspect", "value": win32gui.GetWindowText(edit)}), flush=True)
        return 0
    if msg == win32con.WM_COMMAND and (wparam & 0xffff) == 101:
        print(json.dumps({"event": "submit", "value": win32gui.GetWindowText(edit)}), flush=True)
        return 0
    if msg == win32con.WM_DESTROY:
        win32gui.PostQuitMessage(0)
        return 0
    return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)
wc = win32gui.WNDCLASS()
wc.hInstance = win32api.GetModuleHandle(None)
wc.lpszClassName = "CodexWindowsControlDisposableTest"
wc.lpfnWndProc = callback
win32gui.RegisterClass(wc)
root = win32gui.CreateWindowEx(
    0, wc.lpszClassName, "Windows Control - Disposable Test",
    win32con.WS_OVERLAPPEDWINDOW, win32con.CW_USEDEFAULT, win32con.CW_USEDEFAULT,
    440, 180, 0, 0, wc.hInstance, None
)
edit = win32gui.CreateWindowEx(
    win32con.WS_EX_CLIENTEDGE, "Edit", "",
    win32con.WS_CHILD | win32con.WS_VISIBLE | win32con.WS_TABSTOP | win32con.ES_AUTOHSCROLL,
    20, 20, 280, 30, root, 100, wc.hInstance, None
)
button = win32gui.CreateWindowEx(
    0, "Button", "Submit",
    win32con.WS_CHILD | win32con.WS_VISIBLE | win32con.WS_TABSTOP | win32con.BS_PUSHBUTTON,
    20, 65, 120, 35, root, 101, wc.hInstance, None
)
checkbox = win32gui.CreateWindowEx(
    0, "Button", "Agree",
    win32con.WS_CHILD | win32con.WS_VISIBLE | win32con.WS_TABSTOP | win32con.BS_AUTOCHECKBOX,
    315, 20, 100, 30, root, 102, wc.hInstance, None
)
win32gui.ShowWindow(root, win32con.SW_SHOWNORMAL)
win32gui.UpdateWindow(root)
try:
    win32gui.SetForegroundWindow(root)
except Exception:
    pass
print(json.dumps({
    "event": "ready", "window": root,
    "edit": edit, "button": button, "checkbox": checkbox,
    "edit_rect": win32gui.GetWindowRect(edit),
    "button_rect": win32gui.GetWindowRect(button)
}), flush=True)
win32gui.PumpMessages()
"""


def center(rect: list[int]) -> tuple[int, int]:
    return (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2


def verify_target(window: int, point: tuple[int, int]) -> None:
    if win32gui.GetForegroundWindow() != window:
        raise RuntimeError("Test window is not foreground; refusing mouse/keyboard input.")
    hit = win32gui.WindowFromPoint(point)
    if not hit or win32gui.GetAncestor(hit, win32con.GA_ROOT) != window:
        raise RuntimeError("Another window covers the test point; refusing to click.")


def unpack(result):
    if result.isError:
        raise AssertionError(f"MCP returned a tool error: {result.content!r}")
    assert result.structuredContent is None
    assert len(result.content) == 2
    text, image = result.content
    assert text.type == "text" and image.type == "image"
    with Image.open(io.BytesIO(base64.b64decode(image.data, validate=True))) as picture:
        picture.verify()
    return json.loads(text.text)


async def run_test(form_info: dict, events: queue.Queue):
    params = StdioServerParameters(
        command=str(ROOT / ".venv" / "Scripts" / "python.exe"),
        args=[str(ROOT / "control_server.py")],
        cwd=str(ROOT),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as client:
            await client.initialize()
            tools = await client.list_tools()
            assert {"observe", "act", "read_text", "find_text", "wait", "batch", "form_fill",
                    "clipboard", "edge_browser", "outlook_inbox", "graph_mail"} <= {
                        tool.name for tool in tools.tools
                    }
            observed = unpack(await client.call_tool(
                "observe", {"window_handle": form_info["window"], "max_elements": 50}
            ))
            state = observed["observation"]
            assert "accessibility_error" not in state, state.get("accessibility_error")
            assert state["image"]["mode"] == "window" and state["image"]["status"] == "ok", state["image"]
            client_rect = win32gui.GetClientRect(form_info["window"])
            assert (state["image"]["width"], state["image"]["height"]) == (client_rect[2], client_rect[3])
            elements = state["accessibility"]["elements"]
            edits = [element for element in elements if element["role"] == "Edit"]
            buttons = [
                element for element in elements
                if element["role"] == "Button" and element["name"] == "Submit"
            ]
            assert len(edits) == 1 and len(buttons) == 1, [
                (element.get("role"), element.get("name")) for element in elements
            ]
            print("PASS: MCP observe returned the native form's Edit and Submit controls plus screenshot")

            first_text = "UIA test"
            changed = unpack(await client.call_tool("act", {
                "snapshot_id": state["snapshot_id"],
                "action": "set_value",
                "element_id": edits[0]["id"],
                "text": first_text,
            }))
            assert changed["action_result"]["status"] == "input_sent", changed["action_result"]
            state = changed["observation"]
            edit = next(item for item in state["accessibility"]["elements"] if item["role"] == "Edit")
            read_result = await client.call_tool("read_text", {"snapshot_id": state["snapshot_id"], "element_id": edit["id"]})
            read = json.loads(read_result.content[0].text)
            assert read["read_result"]["ok"] and read["read_result"]["text"] == first_text, read
            search_result = await client.call_tool("find_text", {"snapshot_id": state["snapshot_id"], "query": first_text})
            found = json.loads(search_result.content[0].text)
            assert any(item["element_id"] == edit["id"] for item in found["search_result"]["matches"]), found
            print("PASS: explicit UIA read and search returned the disposable form value")
            button = next(
                item for item in state["accessibility"]["elements"]
                if item["role"] == "Button" and item["name"] == "Submit"
            )
            invoked = unpack(await client.call_tool("act", {
                "snapshot_id": state["snapshot_id"], "action": "invoke", "element_id": button["id"]
            }))
            assert invoked["action_result"]["status"] == "input_sent", invoked["action_result"]
            event = events.get(timeout=5)
            assert event == {"event": "submit", "value": first_text}, event
            print("PASS: accessibility set_value and invoke changed and submitted the real form")

            state = invoked["observation"]
            point = center(form_info["edit_rect"])
            verify_target(form_info["window"], point)
            clicked = unpack(await client.call_tool("act", {
                "snapshot_id": state["snapshot_id"], "action": "click",
                "x": point[0], "y": point[1], "coordinate_space": "screen",
            }))
            assert clicked["action_result"]["status"] == "input_sent", clicked["action_result"]
            selected = unpack(await client.call_tool("act", {
                "snapshot_id": clicked["observation"]["snapshot_id"],
                "action": "key", "key": "CTRL+A",
            }))
            assert selected["action_result"]["status"] == "input_sent", selected["action_result"]
            selection = win32gui.SendMessage(form_info["edit"], win32con.EM_GETSEL, 0, 0)
            assert (selection & 0xFFFF, selection >> 16) == (0, len(first_text)), (
                "CTRL+A did not select the test value", selection & 0xFFFF, selection >> 16
            )
            second_text = "Mouse + keyboard ^%{}"
            typed = unpack(await client.call_tool("act", {
                "snapshot_id": selected["observation"]["snapshot_id"],
                "action": "type", "text": second_text,
            }))
            assert typed["action_result"]["status"] == "input_sent", typed["action_result"]
            point = center(form_info["button_rect"])
            verify_target(form_info["window"], point)
            submitted = unpack(await client.call_tool("act", {
                "snapshot_id": typed["observation"]["snapshot_id"],
                "action": "click", "x": point[0], "y": point[1], "coordinate_space": "screen",
            }))
            assert submitted["action_result"]["status"] == "input_sent", submitted["action_result"]
            event = events.get(timeout=5)
            assert event == {"event": "submit", "value": second_text}, event
            print("PASS: mouse click, keyboard shortcut and literal typing submitted the real form")

            state = submitted["observation"]
            plan = await client.call_tool("form_fill", {
                "snapshot_id": state["snapshot_id"],
                "steps": [
                    {"kind": "text", "selector": {"role": "Edit"}, "value": "One-call form", "verify": True},
                    {"kind": "checkbox", "selector": {"name": "Agree", "role": "CheckBox"}, "desired": True},
                ],
            })
            planned = json.loads(plan.content[0].text)["form_result"]
            assert planned["status"] == "completed", planned
            win32gui.SendMessage(form_info["window"], win32con.WM_APP + 3, 0, 0)
            assert events.get(timeout=5) == {"event": "inspect", "value": "One-call form"}
            assert win32gui.SendMessage(form_info["checkbox"], win32con.BM_GETCHECK, 0, 0) == win32con.BST_CHECKED
            assert planned["completed"] == 2
            print("PASS: one form_fill call set and verified text and a checkbox without submitting")

            # A second disposable window takes foreground. The first remains a
            # background target; no physical input is sent in this portion.
            other = subprocess.Popen([sys.executable, "-u", "-c", FORM],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, encoding="utf-8")
            try:
                other_info = json.loads(other.stdout.readline())
                assert other_info["event"] == "ready", other_info
                if win32gui.GetForegroundWindow() == form_info["window"]:
                    win32gui.SendMessage(form_info["window"], win32con.WM_APP + 1, other.pid, 0)
                    win32gui.SendMessage(other_info["window"], win32con.WM_APP + 2, 0, 0)
                assert win32gui.GetForegroundWindow() == other_info["window"], "Second form did not take foreground"
                cursor = win32gui.GetCursorPos()
                background = unpack(await client.call_tool("observe", {
                    "window_handle": form_info["window"], "max_elements": 50}))
                state = background["observation"]
                edit = next(item for item in state["accessibility"]["elements"] if item["role"] == "Edit")
                changed = unpack(await client.call_tool("act", {
                    "snapshot_id": state["snapshot_id"], "action": "set_value",
                    "element_id": edit["id"], "text": "Background UIA", "background_only": True}))
                assert changed["action_result"]["status"] == "input_sent", changed["action_result"]
                state = changed["observation"]
                button = next(item for item in state["accessibility"]["elements"]
                              if item["role"] == "Button" and item["name"] == "Submit")
                invoked = unpack(await client.call_tool("act", {
                    "snapshot_id": state["snapshot_id"], "action": "invoke",
                    "element_id": button["id"], "background_only": True}))
                assert invoked["action_result"]["status"] == "input_sent", invoked["action_result"]
                assert events.get(timeout=5) == {"event": "submit", "value": "Background UIA"}
                assert win32gui.GetCursorPos() == cursor, "Cursor moved during UIA operation"
                focus_preserved = win32gui.GetForegroundWindow() == other_info["window"]
                print("PASS: UIA set_value and invoke on background disposable form did not move cursor")
                print(f"INFO: foreground preserved by the application: {focus_preserved}; UIA does not guarantee this")
            finally:
                other.terminate()
                other.wait(timeout=5)

            state = invoked["observation"]
            root = next(item for item in state["accessibility"]["elements"]
                        if item.get("handle") == form_info["window"])
            minimize_result = await client.call_tool("act", {
                "snapshot_id": state["snapshot_id"], "action": "minimize",
                "element_id": root["id"], "screenshot": False})
            minimized = json.loads(minimize_result.content[0].text)
            assert minimized["action_result"]["status"] == "input_sent", minimized["action_result"]
            assert win32gui.IsIconic(form_info["window"]), "Disposable window did not minimize"
            state = minimized["observation"]
            root = next(item for item in state["accessibility"]["elements"]
                        if item.get("handle") == form_info["window"])
            restore_result = await client.call_tool("act", {
                "snapshot_id": state["snapshot_id"], "action": "restore",
                "element_id": root["id"], "screenshot": False})
            restored = json.loads(restore_result.content[0].text)
            assert restored["action_result"]["status"] == "input_sent", restored["action_result"]
            assert not win32gui.IsIconic(form_info["window"]), "Disposable window did not restore"
            print("PASS: UIA minimized and restored the disposable native window")


def main():
    events: queue.Queue = queue.Queue()
    process = subprocess.Popen(
        [sys.executable, "-u", "-c", FORM],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert process.stdout is not None

    def read_events():
        for line in process.stdout:
            try:
                events.put(json.loads(line))
            except json.JSONDecodeError:
                events.put({"event": "unexpected_output", "message": line})

    threading.Thread(target=read_events, daemon=True).start()
    try:
        info = events.get(timeout=10)
        assert info["event"] == "ready", info
        asyncio.run(run_test(info, events))
    finally:
        process.terminate()
        process.wait(timeout=5)


if __name__ == "__main__":
    main()

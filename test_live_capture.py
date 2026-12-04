"""Opt-in manual window-capture experiment; never run by unittest discovery.

Run on an interactive Windows desktop from this directory:
    .venv\\Scripts\\python.exe -B test_live_capture.py --run-live

Creates two disposable, solid-color, borderless Tk native windows, then captures
only the target client area before and during overlap. No images are saved,
displayed, transmitted, or copied to the clipboard. Only counts of two exact,
synthetic RGB colors and capture metadata are returned from capture subprocesses.
Do not move either window or interact with the desktop during the experiment.

This is not a privacy proof: a missing color or a failed/blank capture does not
prove isolation, and a match may have another explanation. Tk rendering, DPI,
occlusion, protected surfaces, GPU behavior and competing windows can affect
results. The OS does not provide an isolated desktop here: interruptions or
other topmost windows could affect the target's pixels. The test cannot
guarantee that real application content will never appear in memory; do not
run it with sensitive content visible. No desktop grab or fallback is used.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import os
import queue
import subprocess
import sys
import threading
import time


TARGET_COLOR = (197, 43, 67)
OCCLUDER_COLOR = (30, 191, 78)
TIMEOUT = 12


def _dpi_aware() -> None:
    # Do this independently in each subprocess, before creating/querying windows.
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        pass


def _native_functions():
    user32 = ctypes.windll.user32
    user32.GetAncestor.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.UINT]
    user32.GetAncestor.restype = ctypes.wintypes.HWND
    user32.GetClientRect.argtypes = [ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.RECT)]
    user32.GetClientRect.restype = ctypes.wintypes.BOOL
    user32.ClientToScreen.argtypes = [ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.POINT)]
    user32.ClientToScreen.restype = ctypes.wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        ctypes.wintypes.HWND, ctypes.wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, ctypes.wintypes.UINT,
    ]
    user32.SetWindowPos.restype = ctypes.wintypes.BOOL
    return user32


def _client_rect(user32, hwnd):
    rect = ctypes.wintypes.RECT()
    point = ctypes.wintypes.POINT(0, 0)
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)) or not user32.ClientToScreen(hwnd, ctypes.byref(point)):
        raise RuntimeError("Could not query a test window's client rectangle.")
    return [point.x, point.y, point.x + rect.right - rect.left, point.y + rect.bottom - rect.top]


def _worker() -> None:
    """Own both windows in a subprocess; commands arrive on stdin as JSON."""
    _dpi_aware()
    import tkinter as tk

    user32 = _native_functions()
    root = tk.Tk()
    root.withdraw()
    root.overrideredirect(True)
    root.configure(background="#c52b43")
    root.geometry("320x200+80+80")
    other = tk.Toplevel(root)
    other.withdraw()
    other.overrideredirect(True)
    other.configure(background="#1ebf4e")
    other.geometry("160x120+160+120")
    root.deiconify()
    root.update()

    def hwnd(window):
        handle = user32.GetAncestor(window.winfo_id(), 2)  # GA_ROOT
        if not handle:
            raise RuntimeError("Could not obtain a test window handle.")
        return int(handle)

    target_handle = hwnd(root)

    def topmost(handle):
        # SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
        if not user32.SetWindowPos(handle, ctypes.c_void_p(-1), 0, 0, 0, 0, 0x13):
            raise RuntimeError("Could not place a test window on top.")

    topmost(target_handle)
    root.update()
    commands = queue.Queue()

    def read_commands():
        try:
            for line in sys.stdin:
                commands.put(line.strip())
        finally:
            commands.put("close")

    threading.Thread(target=read_commands, daemon=True).start()

    def emit(payload):
        print(json.dumps(payload), flush=True)

    emit({"event": "ready", "target": target_handle, "target_rect": _client_rect(user32, target_handle)})

    def poll():
        try:
            while True:
                try:
                    command = commands.get_nowait()
                except queue.Empty:
                    break
                if command == "occlude":
                    other.deiconify()
                    other.update()
                    other_handle = hwnd(other)
                    topmost(other_handle)
                    other.update()
                    emit({
                        "event": "occluded",
                        "target_rect": _client_rect(user32, target_handle),
                        "occluder_rect": _client_rect(user32, other_handle),
                    })
                elif command == "close":
                    root.destroy()
                    return
                else:
                    emit({"event": "error", "message": "Unknown worker command."})
            root.after(50, poll)
        except Exception:
            emit({"event": "error", "message": "Test window setup failed."})
            root.destroy()

    root.after(50, poll)
    root.mainloop()


def _capture(hwnd: int) -> None:
    """Capture in a disposable process; output counts only, never image data."""
    _dpi_aware()
    from window_capture import capture_window

    result = capture_window(hwnd)
    report = {
        "status": result.status, "code": result.code, "message": result.message,
        "width": result.width, "height": result.height, "origin": result.origin,
        "warnings": result.warnings,
    }
    if result.image is not None:
        try:
            # Never scan unexpectedly huge images, even from a malfunctioning backend.
            if result.width > 2000 or result.height > 2000:
                report["count_error"] = "Unexpected image dimensions."
            else:
                image = result.image.convert("RGB")
                try:
                    target_count = 0
                    occluder_count = 0
                    for pixel in image.getdata():
                        target_count += pixel == TARGET_COLOR
                        occluder_count += pixel == OCCLUDER_COLOR
                    report["target_color_pixels"] = target_count
                    report["occluder_color_pixels"] = occluder_count
                finally:
                    image.close()
        finally:
            result.image.close()
    print(json.dumps(report), flush=True)


def _stop_process(process) -> None:
    if process is None:
        return
    if process.poll() is None:
        try:
            process.terminate()
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
    if process.stdin:
        process.stdin.close()
    if process.stdout:
        process.stdout.close()


def _run_capture(hwnd: int) -> dict:
    # A native grab can block: timeout and kill the whole capture subprocess.
    command = [sys.executable, "-B", os.path.abspath(__file__), "--capture", str(hwnd)]
    try:
        completed = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"status": "error", "code": "timeout", "message": "Capture subprocess timed out."}
    if completed.returncode:
        return {"status": "error", "code": "capture_process_failed", "message": "Capture subprocess failed."}
    try:
        return json.loads(completed.stdout)
    except (ValueError, TypeError):
        return {"status": "error", "code": "invalid_response", "message": "Capture subprocess returned invalid data."}


def _intersects(a, b):
    return max(a[0], b[0]) < min(a[2], b[2]) and max(a[1], b[1]) < min(a[3], b[3])


def _run_live() -> int:
    if sys.platform != "win32":
        print("This experiment requires an interactive Windows session.")
        return 1
    worker = None
    replies = queue.Queue()
    try:
        worker = subprocess.Popen(
            [sys.executable, "-B", os.path.abspath(__file__), "--worker"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1,
        )

        def read_replies():
            for line in worker.stdout:
                replies.put(line)
            replies.put(None)

        threading.Thread(target=read_replies, daemon=True).start()

        def receive(expected):
            try:
                line = replies.get(timeout=TIMEOUT)
            except queue.Empty:
                raise RuntimeError("Timed out waiting for the test windows.") from None
            if line is None:
                raise RuntimeError("The test-window process exited unexpectedly.")
            try:
                reply = json.loads(line)
            except ValueError:
                raise RuntimeError("Invalid test-window response.") from None
            if reply.get("event") != expected:
                raise RuntimeError("The test-window process reported an error.")
            return reply

        ready = receive("ready")
        time.sleep(0.3)
        baseline = _run_capture(ready["target"])
        worker.stdin.write("occlude\n")
        worker.stdin.flush()
        overlap = receive("occluded")
        time.sleep(0.3)
        if not _intersects(overlap["target_rect"], overlap["occluder_rect"]):
            raise RuntimeError("The test windows did not overlap; results would be inconclusive.")
        occluded = _run_capture(ready["target"])
        print("Unoccluded:", json.dumps(baseline))
        print("Occluded:  ", json.dumps(occluded))
        before = baseline.get("occluder_color_pixels")
        after = occluded.get("occluder_color_pixels")
        if before is None or after is None:
            print("Unrelated test-window color: inconclusive (capture or color counting failed).")
        else:
            print(f"Exact unrelated test-window color: {before} pixels before, {after} during overlap.")
            print("Observed during overlap:", "yes" if after else "no")
            if baseline.get("origin") != occluded.get("origin") or (
                baseline.get("width"), baseline.get("height")
            ) != (occluded.get("width"), occluded.get("height")):
                print("Warning: capture geometry changed; comparisons may not be meaningful.")
        print("No color match, blank output, or capture failure does NOT prove privacy.")
        return 0
    except (OSError, RuntimeError, KeyError, ValueError) as exc:
        print(f"Experiment inconclusive: {exc}")
        print("Failure does NOT prove privacy.")
        return 1
    finally:
        if worker is not None and worker.poll() is None:
            try:
                worker.stdin.write("close\n")
                worker.stdin.flush()
                worker.wait(timeout=3)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                pass
        _stop_process(worker)


if __name__ == "__main__":
    if sys.argv[1:] == ["--run-live"]:
        raise SystemExit(_run_live())
    if sys.argv[1:] == ["--worker"] and sys.platform == "win32":
        _worker()
    elif len(sys.argv) == 3 and sys.argv[1] == "--capture" and sys.platform == "win32":
        _capture(int(sys.argv[2]))
    else:
        print("Manual test only. To run: python -B test_live_capture.py --run-live")

"""Best-effort, in-memory capture of one Windows window's client area.

``capture_window(hwnd)`` returns a CaptureResult. On ``status == "ok"``,
``image`` is a caller-owned PIL Image and ``width``/``height`` are its pixel
dimensions. ``origin`` is either the client area's (x, y) screen origin or
None when a 1:1 mapping could not be established. With a non-None origin,
image pixel (x, y) maps to (origin[0] + x, origin[1] + y). Coordinates use
the calling thread's Windows DPI coordinate context; use per-monitor DPI
awareness consistently with the rest of the application for physical pixels.
Geometry is sampled, not atomic: re-observe before acting.

On failure, status is "error", code and message describe the failure, and
image, dimensions and origin are None. ``warnings`` contains stable codes.
An "ok" status means only that Pillow returned an image, not that its content
is complete, current, unobscured or usable. An all-black image is flagged as
possibly blank, but a genuinely black window is also possible; partial blank
or protected content cannot reliably be detected.

Pillow 13 on Windows uses the window's client DC: title bars and borders are
not included. Occlusion, minimized/hidden/protected windows, GPU rendering,
cross-session access, window changes and DPI virtualization can cause failure,
blank, partial, stale or misaligned output. Capture may block in native code;
there is no timeout. The returned window rendering can itself contain sensitive
data, including content the application displays from elsewhere. Do not treat
this as a content-redaction or security boundary. No desktop capture, fallback,
window manipulation, file writes, or protection bypass is performed.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import sys
from dataclasses import dataclass
from typing import Literal

from PIL import Image, ImageGrab


@dataclass(frozen=True)
class CaptureResult:
    status: Literal["ok", "error"]
    image: Image.Image | None = None
    width: int | None = None
    height: int | None = None
    origin: tuple[int, int] | None = None
    code: str | None = None
    message: str | None = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class _WindowState:
    thread_id: int
    process_id: int
    origin: tuple[int, int]
    size: tuple[int, int]


class _WindowError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def _read_window(hwnd: int) -> _WindowState:
    """Read client geometry in the calling thread's DPI context."""
    if sys.platform != "win32":
        raise _WindowError("unsupported_platform", "Window capture requires Windows.")

    user32 = ctypes.windll.user32
    is_window = user32.IsWindow
    is_window.argtypes = [ctypes.wintypes.HWND]
    is_window.restype = ctypes.wintypes.BOOL
    is_iconic = user32.IsIconic
    is_iconic.argtypes = [ctypes.wintypes.HWND]
    is_iconic.restype = ctypes.wintypes.BOOL
    desktop = user32.GetDesktopWindow
    desktop.argtypes = []
    desktop.restype = ctypes.wintypes.HWND
    get_ids = user32.GetWindowThreadProcessId
    get_ids.argtypes = [ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.DWORD)]
    get_ids.restype = ctypes.wintypes.DWORD
    get_rect = user32.GetClientRect
    get_rect.argtypes = [ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.RECT)]
    get_rect.restype = ctypes.wintypes.BOOL
    to_screen = user32.ClientToScreen
    to_screen.argtypes = [ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.POINT)]
    to_screen.restype = ctypes.wintypes.BOOL

    if not is_window(hwnd):
        raise _WindowError("invalid_window", "The window handle is invalid.")
    if hwnd == desktop():
        raise _WindowError("desktop_not_allowed", "The desktop window is not a capture target.")
    if is_iconic(hwnd):
        raise _WindowError("minimized", "The window is minimized.")

    pid = ctypes.wintypes.DWORD()
    tid = get_ids(hwnd, ctypes.byref(pid))
    rect = ctypes.wintypes.RECT()
    point = ctypes.wintypes.POINT(0, 0)
    if not tid or not pid.value or not get_rect(hwnd, ctypes.byref(rect)) or not to_screen(hwnd, ctypes.byref(point)):
        raise _WindowError("window_query_failed", "Could not query window identity or client geometry.")
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 0 or height <= 0:
        raise _WindowError("empty_client_area", "The window has an empty client area.")
    return _WindowState(int(tid), int(pid.value), (int(point.x), int(point.y)), (int(width), int(height)))


def _error(code: str, message: str) -> CaptureResult:
    return CaptureResult(status="error", code=code, message=message)


def capture_window(hwnd: int) -> CaptureResult:
    """Capture only ``hwnd`` using Pillow's window= parameter; never fall back.

    ``hwnd`` must be a positive integer Windows handle (not a bool). The caller
    owns and should close a returned image when finished. Failures are returned
    rather than raised, including unsupported Pillow/window capture failures.
    """
    if (not isinstance(hwnd, int) or isinstance(hwnd, bool) or
            hwnd <= 0 or hwnd >= 1 << (ctypes.sizeof(ctypes.c_void_p) * 8)):
        return _error("invalid_handle", "Expected a positive, pointer-sized integer window handle.")

    try:
        before = _read_window(hwnd)
    except _WindowError as exc:
        return _error(exc.code, exc.message)
    except Exception:
        return _error("window_query_failed", "Could not query the window.")

    try:
        # Do not pass bbox or all_screens: neither a desktop grab nor a crop.
        image = ImageGrab.grab(window=hwnd)
    except Exception:
        return _error("capture_failed", "Window capture failed; no desktop fallback was attempted.")

    try:
        if not isinstance(image, Image.Image):
            return _error("capture_failed", "Window capture did not return an image.")
        width, height = image.size
        if width <= 0 or height <= 0:
            image.close()
            return _error("capture_failed", "Window capture returned an empty image.")
        try:
            after = _read_window(hwnd)
        except _WindowError as exc:
            image.close()
            return _error(exc.code, exc.message)
        except Exception:
            image.close()
            return _error("window_query_failed", "Could not recheck the window after capture.")
        if (before.thread_id, before.process_id) != (after.thread_id, after.process_id):
            image.close()
            return _error("window_changed", "The window identity changed during capture.")

        warnings = []
        origin = None
        if before.origin == after.origin and before.size == after.size == image.size:
            origin = before.origin
        else:
            warnings.append("mapping_unavailable")
        # A black result is ambiguous, not proof of a failed/protected capture.
        if image.mode == "RGB" and image.getextrema() == ((0, 0), (0, 0), (0, 0)):
            warnings.append("possibly_blank")
        return CaptureResult("ok", image, width, height, origin, warnings=tuple(warnings))
    except Exception:
        if isinstance(image, Image.Image):
            image.close()
        return _error("capture_failed", "Could not process the captured image.")

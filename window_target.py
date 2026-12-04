"""Independent, read-only targeting for UIA window records.

No native calls occur at import or construction. Pass a backend implementing
``identity(handle) -> WindowIdentity`` and ``metadata(identity) -> dict`` to
use mocks. The default backend uses only ordinary Windows read APIs, including
PROCESS_QUERY_LIMITED_INFORMATION; inaccessible process names are None.

Identity checks detect PID/class changes, not recreation with the same PID and
class. Checks are not atomic with subsequent use: revalidate immediately before
each operation and apply the operation's own safeguards. This module does not
activate windows, access the secure desktop, or bypass OS access controls.
"""
from __future__ import annotations

import ctypes
import ntpath
import sys
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Protocol


class WindowTargetError(RuntimeError):
    """Targeting failure with a stable machine-readable ``code``."""
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class WindowIdentity:
    handle: int
    process_id: int
    class_name: str

    def __post_init__(self):
        _positive_int(self.handle, "handle")
        _positive_int(self.process_id, "process_id")
        if not isinstance(self.class_name, str) or not self.class_name:
            raise ValueError("class_name must be a nonempty string")


class WindowBackend(Protocol):
    def identity(self, handle: int) -> WindowIdentity: ...
    def metadata(self, identity: WindowIdentity) -> Mapping[str, Any]: ...


def _positive_int(value: Any, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{name} must be an integer")
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _selector(value: str | None, name: str) -> str | None:
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ValueError(f"{name} must be a nonempty string or None")
    return value


class NativeWindowBackend:
    """Lazy Win32 reader; does not enumerate windows or modify them."""
    def __init__(self):
        self._user32 = self._kernel32 = None

    def _load(self):
        if self._user32 is not None:
            return self._user32, self._kernel32
        if sys.platform != "win32":
            raise WindowTargetError("unavailable", "Native window information requires Windows.")
        from ctypes import wintypes as w
        try:
            u = ctypes.WinDLL("user32", use_last_error=True)
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            def signature(func, args, result):
                func.argtypes = args
                func.restype = result
            signature(u.IsWindow, [w.HWND], w.BOOL)
            signature(u.GetWindowThreadProcessId, [w.HWND, ctypes.POINTER(w.DWORD)], w.DWORD)
            signature(u.GetClassNameW, [w.HWND, w.LPWSTR, ctypes.c_int], ctypes.c_int)
            for f in (u.IsWindowVisible, u.IsWindowEnabled, u.IsIconic, u.IsZoomed):
                signature(f, [w.HWND], w.BOOL)
            signature(u.GetForegroundWindow, [], w.HWND)
            signature(k.OpenProcess, [w.DWORD, w.BOOL, w.DWORD], w.HANDLE)
            signature(k.QueryFullProcessImageNameW, [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)], w.BOOL)
            signature(k.CloseHandle, [w.HANDLE], w.BOOL)
        except Exception:
            raise WindowTargetError("unavailable", "Could not initialize native window APIs.") from None
        self._user32, self._kernel32 = u, k
        return u, k

    def identity(self, handle: int) -> WindowIdentity:
        _positive_int(handle, "handle")
        u, _ = self._load()
        from ctypes import wintypes as w
        if not u.IsWindow(handle):
            raise WindowTargetError("window_not_found", "The window no longer exists or is inaccessible.")
        pid = w.DWORD()
        thread = u.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        name = ctypes.create_unicode_buffer(256)
        length = u.GetClassNameW(handle, name, len(name))
        if not thread or not pid.value or not length:
            raise WindowTargetError("identity_unavailable", "Could not read the window's PID and class.")
        return WindowIdentity(handle, pid.value, name.value)

    def metadata(self, identity: WindowIdentity) -> Mapping[str, Any]:
        u, k = self._load()
        from ctypes import wintypes as w
        process_name = None
        # Read-only limited access, no elevation or privilege changes.
        process = k.OpenProcess(0x1000, False, identity.process_id)
        if process:
            try:
                size = w.DWORD(32768)
                buf = ctypes.create_unicode_buffer(size.value)
                if k.QueryFullProcessImageNameW(process, 0, buf, ctypes.byref(size)):
                    process_name = ntpath.basename(buf.value) or None
            finally:
                k.CloseHandle(process)
        return {
            "process_name": process_name,
            "native_visible": bool(u.IsWindowVisible(identity.handle)),
            "native_enabled": bool(u.IsWindowEnabled(identity.handle)),
            "minimized": bool(u.IsIconic(identity.handle)),
            "maximized": bool(u.IsZoomed(identity.handle)),
            "foreground": u.GetForegroundWindow() == identity.handle,
        }


class WindowTargeter:
    """Resolve only among supplied UIA records; all selectors are conjunctive.

    Title and process comparisons are exact, Unicode case-insensitive; process
    is an executable basename (including extension), not a path or substring.
    HWND is a positive integer. Missing process names fail closed when a process
    selector could otherwise match. Duplicate matching records are ambiguous.
    """
    def __init__(self, backend: WindowBackend | None = None):
        self.backend = backend if backend is not None else NativeWindowBackend()

    def capture(self, record: Mapping[str, Any]) -> WindowIdentity:
        """Read native identity and reject any provided UIA PID/class mismatch."""
        handle = _positive_int(record.get("handle"), "handle")
        identity = self.backend.identity(handle)
        if not isinstance(identity, WindowIdentity) or identity.handle != handle:
            raise WindowTargetError("identity_unavailable", "The backend returned an invalid identity.")
        pid, cls = record.get("process_id"), record.get("class_name")
        if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int) or pid != identity.process_id):
            raise WindowTargetError("identity_mismatch", "The UIA and native window PIDs differ.")
        if cls is not None and (not isinstance(cls, str) or cls != identity.class_name):
            raise WindowTargetError("identity_mismatch", "The UIA and native window classes differ.")
        return identity

    def revalidate(self, identity: WindowIdentity) -> WindowIdentity:
        """Return identity if HWND still has exactly the captured PID and class."""
        if not isinstance(identity, WindowIdentity):
            raise TypeError("identity must be a WindowIdentity")
        try:
            current = self.backend.identity(identity.handle)
        except WindowTargetError as exc:
            if exc.code == "window_not_found":
                raise WindowTargetError("stale_window", "The captured window no longer exists.") from exc
            raise
        if current != identity:
            raise WindowTargetError("stale_window", "The captured window identity changed.")
        return current

    def enrich(self, records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Copy UIA records, adding native fields or a per-record targeting_error.

        A successful record contains ``identity`` (a JSON-compatible dict),
        ``process_name``, ``native_visible``, ``native_enabled``, ``minimized``,
        ``maximized``, and ``foreground``. Unavailable/mismatched identity never
        gets represented as a verified identity. Native status describes Win32
        state, not UIA visibility or proof the window is unobscured.
        """
        result = []
        for record in records:
            item = dict(record)
            # Never trust caller-supplied native fields.
            for key in ("identity", "process_name", "native_visible", "native_enabled", "minimized", "maximized", "foreground", "targeting_error"):
                item.pop(key, None)
            try:
                identity = self.capture(record)
                metadata = dict(self.backend.metadata(identity))
                self.revalidate(identity)
                for key in ("process_name", "native_visible", "native_enabled", "minimized", "maximized", "foreground"):
                    item[key] = metadata.get(key)
                item["identity"] = {"handle": identity.handle, "process_id": identity.process_id, "class_name": identity.class_name}
            except WindowTargetError as exc:
                item["targeting_error"] = {"code": exc.code, "message": str(exc)}
            except (TypeError, ValueError):
                item["targeting_error"] = {"code": "identity_unavailable", "message": "The window record has an invalid handle or identity."}
            result.append(item)
        return result

    def resolve(self, records: Iterable[Mapping[str, Any]], *, handle: int | None = None,
                title: str | None = None, process: str | None = None) -> tuple[dict[str, Any], WindowIdentity]:
        """Return (enriched_record, captured_identity), or raise WindowTargetError.

        At least one selector is required. No match is window_not_found, multiple
        matches ambiguous_window, and an unverifiable candidate fails closed.
        Revalidate the returned identity immediately before every subsequent use.
        """
        if handle is not None:
            _positive_int(handle, "handle")
        title = _selector(title, "title")
        process = _selector(process, "process")
        if handle is None and title is None and process is None:
            raise ValueError("at least one selector is required")
        if process is not None and (ntpath.basename(process) != process or process in (".", "..")):
            raise ValueError("process must be an executable basename")
        # Filter only on original UIA fields; unknown titles could match and must
        # not silently permit selecting a different candidate.
        candidates = []
        uncertain_title = False
        for record in records:
            if handle is not None and record.get("handle") != handle:
                continue
            if title is not None:
                actual = record.get("title")
                if not isinstance(actual, str):
                    uncertain_title = True
                    continue
                if actual.casefold() != title.casefold():
                    continue
            candidates.append(record)
        if uncertain_title:
            raise WindowTargetError("identity_unavailable", "A candidate window title is unavailable.")
        enriched = self.enrich(candidates)
        matches = []
        for item in enriched:
            if "targeting_error" in item:
                err = item["targeting_error"]
                raise WindowTargetError(err["code"], err["message"])
            if process is not None:
                name = item["process_name"]
                if not isinstance(name, str) or not name:
                    raise WindowTargetError("identity_unavailable", "A candidate process name is unavailable.")
                if name.casefold() != process.casefold():
                    continue
            matches.append(item)
        if not matches:
            raise WindowTargetError("window_not_found", "No window matched all selectors.")
        if len(matches) != 1:
            raise WindowTargetError("ambiguous_window", "More than one window matched; provide additional selectors.")
        item = matches[0]
        identity = WindowIdentity(**item["identity"])
        self.revalidate(identity)
        return item, identity

"""Explicitly enabled, text-only Windows clipboard backend (not MCP registration).

Construct ClipboardController(enabled=True) only after the caller has opted in.
Construction/import never touches the clipboard; read_text is the only operation
that retrieves content. write_text replaces *all* existing clipboard formats and
returns metadata only. No operation logs content. Errors have stable ``code``
values and deliberately omit OS/provider error text.

Lengths are Python Unicode code points; CF_UNICODETEXT cannot represent embedded
NUL or unpaired surrogates. Reads reject oversized allocations before copying;
Windows allocation padding can therefore cause conservative rejection. A delayed
rendering clipboard owner may block during GetClipboardData. Use in an
interactive Windows session. This module is not wired into control_server.
"""

from __future__ import annotations

import ctypes
import sys
from typing import Any

MAX_CHARS = 1_000_000
DEFAULT_MAX_CHARS = 100_000
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002


class ClipboardError(RuntimeError):
    """Expected clipboard failure with a stable, content-free code/message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _limit(value: int) -> int:
    if type(value) is not int or not 1 <= value <= MAX_CHARS:
        raise ValueError(f"max_chars must be an integer between 1 and {MAX_CHARS}")
    return value


class ClipboardController:
    """Text-only API. Backend injection is intended for tests/integration.

    ``read_text(max_chars=...)`` returns format, character_count, and text.
    ``write_text(text, max_chars=...)`` returns format and character_count.
    Both reject oversize input rather than truncating. Operations fail closed
    unless enabled is exactly True; no backend is initialized while disabled.
    """

    def __init__(self, *, enabled: bool = False, backend: Any = None) -> None:
        if type(enabled) is not bool:
            raise TypeError("enabled must be a bool")
        self._enabled = enabled
        self._backend = backend

    def _get_backend(self) -> Any:
        if not self._enabled:
            raise ClipboardError("disabled", "Clipboard access is not enabled.")
        if self._backend is None:
            self._backend = _Win32Clipboard()
        return self._backend

    def read_text(self, *, max_chars: int = DEFAULT_MAX_CHARS) -> dict[str, Any]:
        backend = self._get_backend()
        limit = _limit(max_chars)
        try:
            text = backend.read_text(limit)
        except ClipboardError:
            raise
        except Exception:
            raise ClipboardError("read_failed", "Clipboard text read failed.") from None
        if not isinstance(text, str):
            raise ClipboardError("nontext", "Clipboard does not contain supported Unicode text.")
        if len(text) > limit:
            raise ClipboardError("too_large", "Clipboard text exceeds the requested limit.")
        return {"format": "unicode_text", "character_count": len(text), "text": text}

    def write_text(self, text: str, *, max_chars: int = DEFAULT_MAX_CHARS) -> dict[str, Any]:
        backend = self._get_backend()
        limit = _limit(max_chars)
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        if len(text) > limit:
            raise ClipboardError("too_large", "Text exceeds the requested limit.")
        if "\x00" in text:
            raise ValueError("text must not contain NUL characters")
        try:
            text.encode("utf-16-le")
        except UnicodeEncodeError:
            raise ValueError("text must not contain unpaired surrogates") from None
        try:
            backend.write_text(text)
        except ClipboardError:
            raise
        except Exception:
            raise ClipboardError("write_failed", "Clipboard text write failed; clipboard may have been cleared.") from None
        return {"format": "unicode_text", "character_count": len(text)}


class _Win32Clipboard:
    """Win32 operations; a message-only window supplies a valid clipboard owner."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise ClipboardError("unsupported", "Windows clipboard is unavailable on this platform.")
        try:
            self.user = ctypes.WinDLL("user32", use_last_error=True)
            self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            self._configure()
        except Exception:
            raise ClipboardError("unsupported", "Windows clipboard APIs are unavailable.") from None

    def _configure(self) -> None:
        u, k = self.user, self.kernel
        p, i, z, w = ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t, ctypes.c_wchar_p
        u.CreateWindowExW.argtypes = [ctypes.c_ulong, w, w, ctypes.c_ulong, i, i, i, i, p, p, p, p]
        u.CreateWindowExW.restype = p
        u.DestroyWindow.argtypes, u.DestroyWindow.restype = [p], i
        u.OpenClipboard.argtypes, u.OpenClipboard.restype = [p], i
        u.CloseClipboard.argtypes, u.CloseClipboard.restype = [], i
        u.EmptyClipboard.argtypes, u.EmptyClipboard.restype = [], i
        u.IsClipboardFormatAvailable.argtypes, u.IsClipboardFormatAvailable.restype = [ctypes.c_uint], i
        u.GetClipboardData.argtypes, u.GetClipboardData.restype = [ctypes.c_uint], p
        u.SetClipboardData.argtypes, u.SetClipboardData.restype = [ctypes.c_uint, p], p
        k.GlobalAlloc.argtypes, k.GlobalAlloc.restype = [ctypes.c_uint, z], p
        k.GlobalLock.argtypes, k.GlobalLock.restype = [p], p
        k.GlobalUnlock.argtypes, k.GlobalUnlock.restype = [p], i
        k.GlobalSize.argtypes, k.GlobalSize.restype = [p], z
        k.GlobalFree.argtypes, k.GlobalFree.restype = [p], p

    def read_text(self, max_chars: int) -> str:
        u, k = self.user, self.kernel
        if not u.OpenClipboard(None):
            raise ClipboardError("busy", "Unable to open the clipboard.")
        try:
            if not u.IsClipboardFormatAvailable(_CF_UNICODETEXT):
                raise ClipboardError("nontext", "Clipboard does not contain supported Unicode text.")
            handle = u.GetClipboardData(_CF_UNICODETEXT)
            if not handle:
                raise ClipboardError("read_failed", "Unable to retrieve clipboard text.")
            size = k.GlobalSize(handle)
            # A code point can occupy two UTF-16 units; allow allocation padding.
            if size > 4 * max_chars + 4096:
                raise ClipboardError("too_large", "Clipboard text allocation exceeds the requested limit.")
            if size < 2:
                raise ClipboardError("invalid_text", "Clipboard Unicode text is malformed.")
            ptr = k.GlobalLock(handle)
            if not ptr:
                raise ClipboardError("read_failed", "Unable to access clipboard text.")
            try:
                raw = ctypes.string_at(ptr, size)
            finally:
                k.GlobalUnlock(handle)
            end = next((n for n in range(0, len(raw) - 1, 2) if raw[n:n + 2] == b"\0\0"), None)
            if end is None:
                raise ClipboardError("invalid_text", "Clipboard Unicode text is malformed.")
            try:
                text = raw[:end].decode("utf-16-le")
            except UnicodeDecodeError:
                raise ClipboardError("invalid_text", "Clipboard Unicode text is malformed.") from None
            if len(text) > max_chars:
                raise ClipboardError("too_large", "Clipboard text exceeds the requested limit.")
            return text
        finally:
            u.CloseClipboard()

    def write_text(self, text: str) -> None:
        u, k = self.user, self.kernel
        raw = text.encode("utf-16-le") + b"\0\0"
        handle = k.GlobalAlloc(_GMEM_MOVEABLE, len(raw))
        if not handle:
            raise ClipboardError("write_failed", "Unable to allocate clipboard text.")
        owner = None
        opened = False
        transferred = False
        try:
            ptr = k.GlobalLock(handle)
            if not ptr:
                raise ClipboardError("write_failed", "Unable to prepare clipboard text.")
            try:
                ctypes.memmove(ptr, raw, len(raw))
            finally:
                k.GlobalUnlock(handle)
            # HWND_MESSAGE (-3) creates an invisible, non-interactive owner.
            owner = u.CreateWindowExW(0, "STATIC", "", 0, 0, 0, 0, 0, ctypes.c_void_p(-3), None, None, None)
            if not owner:
                raise ClipboardError("write_failed", "Unable to create clipboard owner.")
            if not u.OpenClipboard(owner):
                raise ClipboardError("busy", "Unable to open the clipboard.")
            opened = True
            if not u.EmptyClipboard():
                raise ClipboardError("write_failed", "Unable to clear the clipboard.")
            if not u.SetClipboardData(_CF_UNICODETEXT, handle):
                raise ClipboardError("write_failed", "Unable to set clipboard text; clipboard may have been cleared.")
            transferred = True
        finally:
            if opened:
                u.CloseClipboard()
            if owner:
                u.DestroyWindow(owner)
            if not transferred:
                k.GlobalFree(handle)

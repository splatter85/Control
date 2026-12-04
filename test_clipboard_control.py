"""Clipboard backend tests. All clipboard and Win32 calls are fakes."""
from __future__ import annotations

import ctypes
import unittest
from unittest.mock import Mock, patch

import clipboard_control as clipboard


class FakeBackend:
    def __init__(self, text=""):
        self.text = text
        self.reads = []
        self.writes = []

    def read_text(self, limit):
        self.reads.append(limit)
        return self.text

    def write_text(self, text):
        self.writes.append(text)


class ControllerTests(unittest.TestCase):
    def test_disabled_is_default_and_never_constructs_or_calls_backend(self):
        fake = FakeBackend("secret")
        for controller in (clipboard.ClipboardController(), clipboard.ClipboardController(backend=fake)):
            with patch.object(clipboard, "_Win32Clipboard") as constructor:
                for op in (lambda: controller.read_text(), lambda: controller.write_text("x")):
                    with self.assertRaises(clipboard.ClipboardError) as caught:
                        op()
                    self.assertEqual(caught.exception.code, "disabled")
                constructor.assert_not_called()
        self.assertEqual((fake.reads, fake.writes), ([], []))
        with self.assertRaises(TypeError):
            clipboard.ClipboardController(enabled=1)

    def test_read_only_when_requested_and_preserves_unicode(self):
        text = "Résumé 中文 \U0001f642\r\n"
        fake = FakeBackend(text)
        controller = clipboard.ClipboardController(enabled=True, backend=fake)
        self.assertEqual(fake.reads, [])
        result = controller.read_text(max_chars=len(text))
        self.assertEqual(result, {"format": "unicode_text", "character_count": len(text), "text": text})
        self.assertEqual(fake.reads, [len(text)])

    def test_write_returns_metadata_only_and_never_reads(self):
        text = "A\U0001f642é"
        fake = FakeBackend("private")
        result = clipboard.ClipboardController(enabled=True, backend=fake).write_text(text, max_chars=3)
        self.assertEqual(result, {"format": "unicode_text", "character_count": 3})
        self.assertEqual(fake.writes, [text])
        self.assertEqual(fake.reads, [])
        self.assertNotIn(text, repr(result))

    def test_limits_and_validation_before_any_clipboard_io(self):
        fake = FakeBackend()
        c = clipboard.ClipboardController(enabled=True, backend=fake)
        for limit in (0, -1, clipboard.MAX_CHARS + 1, True, 1.0, "10"):
            with self.subTest(limit=limit):
                with self.assertRaises(ValueError):
                    c.read_text(max_chars=limit)
                with self.assertRaises(ValueError):
                    c.write_text("x", max_chars=limit)
        for text in (None, b"binary"):
            with self.assertRaises(TypeError):
                c.write_text(text)
        for text in ("x\x00y", "\ud800"):
            with self.assertRaises(ValueError):
                c.write_text(text)
        with self.assertRaises(clipboard.ClipboardError) as caught:
            c.write_text("abc", max_chars=2)
        self.assertEqual(caught.exception.code, "too_large")
        self.assertEqual((fake.reads, fake.writes), ([], []))

    def test_backend_results_and_exceptions_are_sanitized(self):
        fake = Mock()
        c = clipboard.ClipboardController(enabled=True, backend=fake)
        fake.read_text.return_value = b"not text"
        with self.assertRaises(clipboard.ClipboardError) as caught:
            c.read_text()
        self.assertEqual(caught.exception.code, "nontext")
        fake.read_text.return_value = "abc"
        with self.assertRaises(clipboard.ClipboardError) as caught:
            c.read_text(max_chars=2)
        self.assertEqual(caught.exception.code, "too_large")
        for method in ("read_text", "write_text"):
            getattr(fake, method).side_effect = RuntimeError("private-content")
            with self.assertRaises(clipboard.ClipboardError) as caught:
                getattr(c, method)(*["private-content"] if method == "write_text" else [])
            self.assertNotIn("private-content", str(caught.exception))
            self.assertTrue(caught.exception.__suppress_context__)

    def test_unsupported_platform_is_explicit_and_lazy(self):
        with patch.object(clipboard.sys, "platform", "not-windows"):
            c = clipboard.ClipboardController(enabled=True)
            with self.assertRaises(clipboard.ClipboardError) as caught:
                c.read_text()
            self.assertEqual(caught.exception.code, "unsupported")


class NativeFakes:
    def __init__(self, raw=b"\0\0"):
        self.buffer = ctypes.create_string_buffer(raw, max(len(raw), 1))
        self.user = Mock()
        self.kernel = Mock()
        self.user.OpenClipboard.return_value = 1
        self.user.IsClipboardFormatAvailable.return_value = 1
        self.user.GetClipboardData.return_value = 123
        self.user.CreateWindowExW.return_value = 321
        self.user.EmptyClipboard.return_value = 1
        self.user.SetClipboardData.return_value = 123
        self.kernel.GlobalSize.return_value = len(raw)
        self.kernel.GlobalLock.side_effect = lambda _: ctypes.addressof(self.buffer)
        self.kernel.GlobalAlloc.side_effect = self.alloc
        self.native = object.__new__(clipboard._Win32Clipboard)
        self.native.user = self.user
        self.native.kernel = self.kernel

    def alloc(self, flags, size):
        self.buffer = ctypes.create_string_buffer(size)
        return 123


class NativeTests(unittest.TestCase):
    def test_read_unicode_and_unlock_close(self):
        text = "é\U0001f600中文"
        fake = NativeFakes(text.encode("utf-16-le") + b"\0\0")
        self.assertEqual(fake.native.read_text(len(text)), text)
        fake.user.OpenClipboard.assert_called_once_with(None)
        fake.kernel.GlobalUnlock.assert_called_once_with(123)
        fake.user.CloseClipboard.assert_called_once_with()
        fake.user.EmptyClipboard.assert_not_called()

    def test_read_rejects_nontext_and_oversized_before_memory_copy(self):
        fake = NativeFakes()
        fake.user.IsClipboardFormatAvailable.return_value = 0
        with self.assertRaises(clipboard.ClipboardError) as caught:
            fake.native.read_text(2)
        self.assertEqual(caught.exception.code, "nontext")
        fake.user.GetClipboardData.assert_not_called()
        fake.user.CloseClipboard.assert_called_once()
        fake = NativeFakes()
        fake.kernel.GlobalSize.return_value = 5000
        with self.assertRaises(clipboard.ClipboardError) as caught:
            fake.native.read_text(2)
        self.assertEqual(caught.exception.code, "too_large")
        fake.kernel.GlobalLock.assert_not_called()
        fake.user.CloseClipboard.assert_called_once()

    def test_read_rejects_invalid_and_long_text(self):
        for raw, limit, code in ((b"A\0B\0", 10, "invalid_text"),
                                 (b"\x00\xd8\0\0", 10, "invalid_text"),
                                 ("abc".encode("utf-16-le") + b"\0\0", 2, "too_large")):
            with self.subTest(code=code, raw=raw):
                fake = NativeFakes(raw)
                with self.assertRaises(clipboard.ClipboardError) as caught:
                    fake.native.read_text(limit)
                self.assertEqual(caught.exception.code, code)
                fake.kernel.GlobalUnlock.assert_called_once()
                fake.user.CloseClipboard.assert_called_once()

    def test_write_transfers_prepared_unicode_memory_without_read(self):
        fake = NativeFakes()
        text = "x\U0001f642é"
        fake.native.write_text(text)
        self.assertEqual(fake.buffer.raw, text.encode("utf-16-le") + b"\0\0")
        fake.user.OpenClipboard.assert_called_once_with(321)
        fake.user.SetClipboardData.assert_called_once_with(13, 123)
        fake.kernel.GlobalFree.assert_not_called()
        fake.user.CloseClipboard.assert_called_once()
        fake.user.DestroyWindow.assert_called_once_with(321)
        fake.user.GetClipboardData.assert_not_called()

    def test_write_failure_cleans_resources_and_reports_destructive_failure(self):
        for stage in ("lock", "window", "open", "empty", "set"):
            with self.subTest(stage=stage):
                fake = NativeFakes()
                if stage == "lock":
                    fake.kernel.GlobalLock.side_effect = None
                    fake.kernel.GlobalLock.return_value = 0
                elif stage == "window":
                    fake.user.CreateWindowExW.return_value = 0
                elif stage == "open":
                    fake.user.OpenClipboard.return_value = 0
                elif stage == "empty":
                    fake.user.EmptyClipboard.return_value = 0
                else:
                    fake.user.SetClipboardData.return_value = 0
                with self.assertRaises(clipboard.ClipboardError) as caught:
                    fake.native.write_text("secret")
                self.assertNotIn("secret", str(caught.exception))
                fake.kernel.GlobalFree.assert_called_once_with(123)
                self.assertEqual(fake.user.CloseClipboard.call_count, int(stage in ("empty", "set")))
                self.assertEqual(fake.user.DestroyWindow.call_count, int(stage not in ("lock", "window")))
                fake.user.GetClipboardData.assert_not_called()
                if stage == "set":
                    self.assertIn("cleared", str(caught.exception))

    def test_open_failure_never_closes_or_reads(self):
        fake = NativeFakes()
        fake.user.OpenClipboard.return_value = 0
        with self.assertRaises(clipboard.ClipboardError) as caught:
            fake.native.read_text(10)
        self.assertEqual(caught.exception.code, "busy")
        fake.user.CloseClipboard.assert_not_called()
        fake.user.GetClipboardData.assert_not_called()


if __name__ == "__main__":
    unittest.main()

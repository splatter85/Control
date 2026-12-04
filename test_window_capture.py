"""Mock-only tests: never capture a real window or desktop."""

import ctypes
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PIL import Image

import window_capture as capture


class WindowCaptureTests(unittest.TestCase):
    def setUp(self):
        self.state = capture._WindowState(11, 22, (-500, 37), (4, 3))
        self.image = Image.new("RGB", (4, 3), "red")
        self.reader = patch.object(capture, "_read_window", return_value=self.state).start()
        self.grab = patch.object(capture.ImageGrab, "grab", return_value=self.image).start()
        self.addCleanup(patch.stopall)
        self.addCleanup(self.image.close)

    def test_success_uses_only_window_and_client_origin(self):
        result = capture.capture_window(123)
        self.grab.assert_called_once_with(window=123)
        self.assertEqual(self.reader.call_count, 2)
        self.assertEqual(result.status, "ok")
        self.assertIs(result.image, self.image)
        self.assertEqual((result.width, result.height), (4, 3))
        self.assertEqual(result.origin, (-500, 37))
        self.assertEqual(result.warnings, ())
        self.assertIsNone(result.code)

    def test_invalid_arguments_never_capture(self):
        for value in (None, True, False, 0, -1, 1.5, "123", 1 << 100):
            with self.subTest(value=value):
                result = capture.capture_window(value)
                self.assertEqual(result.code, "invalid_handle")
                self.assertIsNone(result.image)
        self.reader.assert_not_called()
        self.grab.assert_not_called()

    def test_invalid_minimized_desktop_and_empty_are_rejected(self):
        for code in ("invalid_window", "minimized", "desktop_not_allowed", "empty_client_area"):
            with self.subTest(code=code):
                self.reader.side_effect = capture._WindowError(code, "unavailable")
                result = capture.capture_window(123)
                self.assertEqual((result.status, result.code), ("error", code))
                self.assertIsNone(result.image)
        self.grab.assert_not_called()

    def test_pillow_failure_does_not_fall_back_or_leak_error_text(self):
        self.grab.side_effect = RuntimeError("private data")
        result = capture.capture_window(123)
        self.assertEqual(result.code, "capture_failed")
        self.assertNotIn("private data", result.message)
        self.assertIsNone(result.image)
        self.grab.assert_called_once_with(window=123)

    def test_old_pillow_without_window_support_does_not_fall_back(self):
        self.grab.side_effect = TypeError("unexpected keyword argument 'window'")
        self.assertEqual(capture.capture_window(123).code, "capture_failed")
        self.grab.assert_called_once_with(window=123)

    def test_size_mismatch_suppresses_mapping(self):
        self.reader.return_value = capture._WindowState(11, 22, (-500, 37), (8, 6))
        result = capture.capture_window(123)
        self.assertEqual((result.width, result.height), (4, 3))
        self.assertIsNone(result.origin)
        self.assertIn("mapping_unavailable", result.warnings)

    def test_move_or_resize_suppresses_mapping(self):
        for after in (
            capture._WindowState(11, 22, (10, 20), (4, 3)),
            capture._WindowState(11, 22, (-500, 37), (5, 3)),
        ):
            with self.subTest(after=after):
                self.reader.side_effect = [self.state, after]
                result = capture.capture_window(123)
                self.assertEqual(result.status, "ok")
                self.assertIsNone(result.origin)
                self.assertIn("mapping_unavailable", result.warnings)

    def test_handle_identity_change_discards_image(self):
        self.reader.side_effect = [self.state, capture._WindowState(12, 22, (-500, 37), (4, 3))]
        result = capture.capture_window(123)
        self.assertEqual(result.code, "window_changed")
        self.assertIsNone(result.image)
        with self.assertRaises(ValueError):
            self.image.getpixel((0, 0))

    def test_minimized_after_capture_discards_image(self):
        self.reader.side_effect = [self.state, capture._WindowError("minimized", "minimized")]
        result = capture.capture_window(123)
        self.assertEqual(result.code, "minimized")
        self.assertIsNone(result.image)

    def test_query_exception_after_capture_discards_image(self):
        self.reader.side_effect = [self.state, RuntimeError("private data")]
        result = capture.capture_window(123)
        self.assertEqual(result.code, "window_query_failed")
        self.assertNotIn("private data", result.message)
        self.assertIsNone(result.image)
        with self.assertRaises(ValueError):
            self.image.getpixel((0, 0))

    def test_black_is_warning_not_definite_failure(self):
        self.image.paste("black", (0, 0, 4, 3))
        result = capture.capture_window(123)
        self.assertEqual(result.status, "ok")
        self.assertIn("possibly_blank", result.warnings)

    def test_generic_query_failure_is_sanitized_and_no_capture(self):
        self.reader.side_effect = RuntimeError("private data")
        result = capture.capture_window(123)
        self.assertEqual(result.code, "window_query_failed")
        self.assertNotIn("private data", result.message)
        self.grab.assert_not_called()

    def test_bad_capture_result(self):
        self.grab.return_value = None
        result = capture.capture_window(123)
        self.assertEqual(result.code, "capture_failed")
        self.assertIsNone(result.image)

    def test_unsupported_platform(self):
        with patch.object(capture.sys, "platform", "not-windows"):
            with self.assertRaises(capture._WindowError) as error:
                # Bypass the mocked reader without touching a real window.
                _real_read_window(123)
        self.assertEqual(error.exception.code, "unsupported_platform")


_real_read_window = capture._read_window


class NativeWindowQueryTests(unittest.TestCase):
    def setUp(self):
        self.user32 = MagicMock()
        self.user32.IsWindow.return_value = 1
        self.user32.IsIconic.return_value = 0
        self.user32.GetDesktopWindow.return_value = 999

        def ids(hwnd, pid):
            ctypes.cast(pid, ctypes.POINTER(ctypes.wintypes.DWORD)).contents.value = 22
            return 11

        def rect(hwnd, value):
            r = ctypes.cast(value, ctypes.POINTER(ctypes.wintypes.RECT)).contents
            r.left, r.top, r.right, r.bottom = 0, 0, 4, 3
            return 1

        def point(hwnd, value):
            p = ctypes.cast(value, ctypes.POINTER(ctypes.wintypes.POINT)).contents
            p.x, p.y = -500, 37
            return 1

        self.user32.GetWindowThreadProcessId.side_effect = ids
        self.user32.GetClientRect.side_effect = rect
        self.user32.ClientToScreen.side_effect = point
        self.platform = patch.object(capture.sys, "platform", "win32")
        self.dll = patch.object(capture.ctypes, "windll", SimpleNamespace(user32=self.user32), create=True)
        self.platform.start()
        self.dll.start()
        self.addCleanup(self.platform.stop)
        self.addCleanup(self.dll.stop)

    def test_queries_client_geometry_and_identity(self):
        self.assertEqual(_real_read_window(123), capture._WindowState(11, 22, (-500, 37), (4, 3)))
        self.user32.GetClientRect.assert_called_once()
        self.user32.ClientToScreen.assert_called_once()

    def test_invalid_desktop_and_minimized_short_circuit(self):
        cases = (
            ("invalid_window", lambda: setattr(self.user32.IsWindow, "return_value", 0), 123),
            ("desktop_not_allowed", lambda: None, 999),
            ("minimized", lambda: setattr(self.user32.IsIconic, "return_value", 1), 123),
        )
        for code, setup, hwnd in cases:
            with self.subTest(code=code):
                self.user32.IsWindow.return_value = 1
                self.user32.IsIconic.return_value = 0
                setup()
                with self.assertRaises(capture._WindowError) as error:
                    _real_read_window(hwnd)
                self.assertEqual(error.exception.code, code)
        self.user32.GetClientRect.assert_not_called()

    def test_query_failure_and_zero_client_area(self):
        self.user32.GetClientRect.side_effect = None
        self.user32.GetClientRect.return_value = 0
        with self.assertRaises(capture._WindowError) as error:
            _real_read_window(123)
        self.assertEqual(error.exception.code, "window_query_failed")
        self.user32.GetClientRect.return_value = 1  # RECT stays zero-initialized.
        with self.assertRaises(capture._WindowError) as error:
            _real_read_window(123)
        self.assertEqual(error.exception.code, "empty_client_area")


if __name__ == "__main__":
    unittest.main()

"""Mock-only window-target tests: no real desktop or native API calls."""
import ctypes
import sys
import unittest
from unittest.mock import patch

from window_target import NativeWindowBackend, WindowIdentity, WindowTargetError, WindowTargeter


class FakeBackend:
    def __init__(self):
        self.identities = {11: WindowIdentity(11, 101, "ClassA"), 22: WindowIdentity(22, 202, "ClassB")}
        self.names = {101: "Example.exe", 202: "Other.exe"}
        self.changes = {}
        self.reads = []

    def identity(self, handle):
        self.reads.append(handle)
        if handle in self.changes:
            return self.changes.pop(handle)
        if handle not in self.identities:
            raise WindowTargetError("window_not_found", "gone")
        return self.identities[handle]

    def metadata(self, identity):
        return {"process_name": self.names[identity.process_id], "native_visible": True,
                "native_enabled": False, "minimized": False, "maximized": True, "foreground": False}


def record(handle=11, title="Editor", pid=101, cls="ClassA"):
    return {"handle": handle, "title": title, "process_id": pid, "class_name": cls,
            "visible": False, "bounds": {"left": 1}}


class TargetTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeBackend()
        self.target = WindowTargeter(self.backend)
        self.first = record()
        self.second = record(22, "Editor", 202, "ClassB")

    def assert_code(self, code, fn, *args, **kwargs):
        with self.assertRaises(WindowTargetError) as cm:
            fn(*args, **kwargs)
        self.assertEqual(cm.exception.code, code)

    def test_enrich_copies_and_preserves_uia_data(self):
        result = self.target.enrich([self.first])[0]
        self.assertEqual(result["identity"], {"handle": 11, "process_id": 101, "class_name": "ClassA"})
        self.assertEqual(result["process_name"], "Example.exe")
        self.assertFalse(result["visible"])
        self.assertTrue(result["native_visible"])
        self.assertTrue(result["maximized"])
        self.assertNotIn("identity", self.first)
        self.assertEqual(self.backend.reads, [11, 11])

    def test_combined_selectors_case_insensitive_and_identity(self):
        item, ident = self.target.resolve([self.first, self.second], title="EDITOR", process="EXAMPLE.EXE")
        self.assertEqual(ident, WindowIdentity(11, 101, "ClassA"))
        self.assertEqual(item["handle"], 11)
        self.assertEqual(self.target.resolve([self.first], handle=11)[1], ident)
        self.assertEqual(self.target.resolve([self.first], process="example.exe")[1], ident)

    def test_ambiguity_and_no_match(self):
        self.assert_code("ambiguous_window", self.target.resolve, [self.first, self.second], title="editor")
        self.assert_code("ambiguous_window", self.target.resolve, [self.first, self.first], handle=11)
        self.assert_code("window_not_found", self.target.resolve, [self.first], title="not editor")
        self.assert_code("window_not_found", self.target.resolve, [self.first], handle=22)
        self.assert_code("window_not_found", self.target.resolve, [self.first], handle=11, process="other.exe")

    def test_missing_process_and_title_fail_closed(self):
        self.backend.names[202] = None
        self.assert_code("identity_unavailable", self.target.resolve, [self.first, self.second], title="editor", process="example.exe")
        self.assert_code("identity_unavailable", self.target.resolve, [self.first, record(22, None, 202, "ClassB")], title="editor")
        item, _ = self.target.resolve([self.first, self.second], handle=11, process="example.exe")
        self.assertEqual(item["handle"], 11)
        self.assertIsNone(self.target.enrich([self.second])[0]["process_name"])

    def test_mismatch_and_missing_optional_uia_properties(self):
        for bad in (record(pid=202), record(cls="Other"), record(pid=True), record(cls="")):
            with self.subTest(bad=bad):
                self.assert_code("identity_mismatch", self.target.capture, bad)
                enriched = self.target.enrich([bad])[0]
                self.assertNotIn("identity", enriched)
                self.assertEqual(enriched["targeting_error"]["code"], "identity_mismatch")
                self.assert_code("identity_mismatch", self.target.resolve, [bad], handle=11)
        self.assertEqual(self.target.capture(record(pid=None, cls=None)), WindowIdentity(11, 101, "ClassA"))

    def test_stale_pid_class_or_missing_handle(self):
        ident = self.target.capture(self.first)
        for changed in (WindowIdentity(11, 999, "ClassA"), WindowIdentity(11, 101, "Different"), WindowIdentity(22, 101, "ClassA")):
            self.backend.changes[11] = changed
            self.assert_code("stale_window", self.target.revalidate, ident)
        del self.backend.identities[11]
        self.assert_code("stale_window", self.target.revalidate, ident)
        self.assert_code("window_not_found", self.target.resolve, [self.first], handle=11)

    def test_change_during_metadata_is_never_selected(self):
        original = self.backend.metadata
        def changing(identity):
            data = original(identity)
            self.backend.identities[11] = WindowIdentity(11, 333, "ClassA")
            return data
        self.backend.metadata = changing
        self.assert_code("stale_window", self.target.resolve, [self.first], handle=11)

    def test_revalidate_after_enrichment_and_before_resolve_return(self):
        original = self.backend.identity
        def changing(handle):
            if len(self.backend.reads) == 2:
                return WindowIdentity(11, 101, "NewClass")
            return original(handle)
        self.backend.identity = changing
        self.assert_code("stale_window", self.target.resolve, [self.first], handle=11)

    def test_forged_enrichment_is_discarded_on_failure(self):
        bad = record(pid=999)
        bad.update(identity={"handle": 11}, process_name="forged", foreground=True)
        result = self.target.enrich([bad])[0]
        for key in ("identity", "process_name", "foreground"):
            self.assertNotIn(key, result)
        self.assertEqual(result["targeting_error"]["code"], "identity_mismatch")

    def test_invalid_inputs(self):
        for handle in (True, 0, -1, "11"):
            with self.subTest(handle=handle), self.assertRaises((ValueError, TypeError)):
                self.target.resolve([self.first], handle=handle)
        for kwargs in ({}, {"title": " "}, {"process": ""}, {"process": r"C:\test.exe"}, {"process": "dir/test.exe"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.target.resolve([self.first], **kwargs)
        self.assertEqual(self.target.enrich([record(handle=None)])[0]["targeting_error"]["code"], "identity_unavailable")
        with self.assertRaises(TypeError):
            self.target.revalidate({"handle": 11})

    def test_backend_wrong_handle_is_rejected(self):
        self.backend.changes[11] = WindowIdentity(22, 101, "ClassA")
        self.assert_code("identity_unavailable", self.target.capture, self.first)


class NativeTests(unittest.TestCase):
    def test_constructor_and_import_do_not_load_native_apis(self):
        with patch.object(ctypes, "WinDLL", side_effect=AssertionError("native API loaded"), create=True):
            NativeWindowBackend()
            WindowTargeter()

    def test_win32_adapter_with_fake_dlls(self):
        # All functions and pointer outputs are synthetic; no Win32 calls occur.
        from ctypes import wintypes as w
        class Func:
            def __init__(self, fn): self.fn = fn
            def __call__(self, *a): return self.fn(*a)
        class DLL: pass
        u, k = DLL(), DLL()
        u.IsWindow = Func(lambda h: 1)
        def get_pid(h, out):
            ctypes.cast(out, ctypes.POINTER(w.DWORD))[0] = 101
            return 9
        def get_class(h, buf, size):
            buf.value = "ClassA"
            return len(buf.value)
        u.GetWindowThreadProcessId = Func(get_pid)
        u.GetClassNameW = Func(get_class)
        u.IsWindowVisible = Func(lambda h: 1)
        u.IsWindowEnabled = Func(lambda h: 0)
        u.IsIconic = Func(lambda h: 1)
        u.IsZoomed = Func(lambda h: 0)
        u.GetForegroundWindow = Func(lambda: 11)
        closed = []
        opened = []
        k.OpenProcess = Func(lambda flags, inherit, pid: opened.append((flags, inherit, pid)) or 999)
        def query(handle, flags, buf, size):
            buf.value = r"C:\Apps\Example.exe"
            return 1
        k.QueryFullProcessImageNameW = Func(query)
        k.CloseHandle = Func(lambda h: closed.append(h) or 1)
        with patch.object(sys, "platform", "win32"), patch.object(ctypes, "WinDLL", side_effect=[u, k], create=True):
            b = NativeWindowBackend()
            ident = b.identity(11)
            self.assertEqual(ident, WindowIdentity(11, 101, "ClassA"))
            data = b.metadata(ident)
            self.assertEqual(data, {"process_name": "Example.exe", "native_visible": True,
                                    "native_enabled": False, "minimized": True, "maximized": False, "foreground": True})
            self.assertEqual(closed, [999])
            self.assertEqual(opened, [(0x1000, False, 101)])
            k.QueryFullProcessImageNameW = Func(lambda *args: 0)
            self.assertIsNone(b.metadata(ident)["process_name"])
            self.assertEqual(closed, [999, 999])
            self.assertEqual(u.GetForegroundWindow.restype, w.HWND)
            k.OpenProcess = Func(lambda *args: 0)
            self.assertIsNone(b.metadata(ident)["process_name"])
            self.assertEqual(closed, [999, 999])
            u.GetWindowThreadProcessId = Func(lambda *args: 0)
            with self.assertRaises(WindowTargetError) as unavailable:
                b.identity(11)
            self.assertEqual(unavailable.exception.code, "identity_unavailable")
            u.IsWindow = Func(lambda h: 0)
            with self.assertRaises(WindowTargetError) as cm:
                b.identity(11)
            self.assertEqual(cm.exception.code, "window_not_found")


if __name__ == "__main__":
    unittest.main()

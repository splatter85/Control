"""Offline tests: no browser, Outlook, credentials, or network required."""
import io
import json
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest.mock import Mock, patch

import app_adapters as a


def setUpModule():
    # Fail closed if a future test forgets to fake HTTP or browser startup.
    global _network_guard, _process_guard
    _network_guard = patch("socket.socket.connect", side_effect=AssertionError("network forbidden in tests"))
    _process_guard = patch("subprocess.Popen", side_effect=AssertionError("process startup forbidden in tests"))
    _network_guard.start()
    _process_guard.start()


def tearDownModule():
    _process_guard.stop()
    _network_guard.stop()


class FakeResponse:
    def __init__(self, status, value=None, raw=None):
        self.status = status
        self.raw = raw if raw is not None else json.dumps(value).encode()
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self, size):
        return self.raw[:size]


class EdgeTests(unittest.TestCase):
    def test_reads_existing_driver_only(self):
        driver = Mock()
        driver.title = "Example"
        driver.find_element.return_value.text = "hello world"
        reader = a.EdgeReader(driver)
        self.assertEqual(reader.page_title(), "Example")
        self.assertEqual(reader.text(".message", max_chars=5), "hello")
        driver.find_element.assert_called_once_with("css selector", ".message")
        driver.get.assert_not_called()
        driver.quit.assert_not_called()

    def test_validation_and_sanitized_failure(self):
        driver = Mock()
        driver.find_element.side_effect = Exception("secret value")
        reader = a.EdgeReader(driver)
        with self.assertRaisesRegex(a.AdapterError, "element read failed") as exc:
            reader.text("x")
        self.assertNotIn("secret", str(exc.exception))
        for chars in (0, 100001, True):
            with self.assertRaises(ValueError):
                reader.text("x", max_chars=chars)
        with self.assertRaises(ValueError):
            reader.text(" ")


class OutlookTests(unittest.TestCase):
    def test_fake_com_inbox_and_initialization(self):
        items = Mock()
        items.Count = 1
        items.Item.return_value = types.SimpleNamespace(EntryID="ID", Subject="Hi", SenderName="S", ReceivedTime="now")
        app = Mock()
        app.GetNamespace.return_value.GetDefaultFolder.return_value.Items = items
        pythoncom = types.ModuleType("pythoncom")
        pythoncom.CoInitialize = Mock()
        pythoncom.CoUninitialize = Mock()
        win32 = types.ModuleType("win32com")
        win32.__path__ = []
        client = types.ModuleType("win32com.client")
        client.GetActiveObject = Mock(return_value=app)
        win32.client = client
        with patch.dict("sys.modules", {"pythoncom": pythoncom, "win32com": win32, "win32com.client": client}):
            messages = a.OutlookReader().inbox(limit=1)
        self.assertEqual(messages, [{"entry_id": "ID", "subject": "Hi", "sender": "S", "received_time": "now"}])
        client.GetActiveObject.assert_called_once_with("Outlook.Application")
        app.GetNamespace.return_value.GetDefaultFolder.assert_called_once_with(6)
        pythoncom.CoInitialize.assert_called_once()
        pythoncom.CoUninitialize.assert_called_once()

    def test_com_error_sanitized_and_uninitialized(self):
        pythoncom = types.ModuleType("pythoncom")
        pythoncom.CoInitialize = Mock()
        pythoncom.CoUninitialize = Mock()
        win32 = types.ModuleType("win32com")
        win32.__path__ = []
        client = types.ModuleType("win32com.client")
        client.GetActiveObject = Mock(side_effect=Exception("secret"))
        win32.client = client
        with patch.dict("sys.modules", {"pythoncom": pythoncom, "win32com": win32, "win32com.client": client}):
            with self.assertRaises(a.AdapterError) as caught:
                a.OutlookReader().inbox()
        self.assertNotIn("secret", str(caught.exception))
        pythoncom.CoUninitialize.assert_called_once()

    def test_dependency_error(self):
        with patch.dict("sys.modules", {"pythoncom": None}):
            with self.assertRaisesRegex(a.AdapterError, "pywin32"):
                a.OutlookReader().inbox()

    def test_timeout_does_not_spawn_unbounded_workers_and_recovers(self):
        started, release, done = threading.Event(), threading.Event(), threading.Event()
        def slow(limit):
            started.set()
            release.wait(2)
            done.set()
            return []
        reader = a.OutlookReader(timeout=0.02)
        with patch.object(a, "_read_outlook_inbox", side_effect=slow) as read:
            try:
                with self.assertRaises(a.AdapterTimeout):
                    reader.inbox()
                self.assertTrue(started.is_set())
                with self.assertRaisesRegex(a.AdapterError, "still running"):
                    reader.inbox()
                self.assertEqual(read.call_count, 1)
            finally:
                release.set()
                self.assertTrue(done.wait(1))
            deadline = time.monotonic() + 1
            while reader._busy.locked() and time.monotonic() < deadline:
                time.sleep(0.001)
            self.assertEqual(reader.inbox(), [])


class GraphTests(unittest.TestCase):
    def setUp(self):
        self.opener = Mock()
        self.patch = patch.object(urllib.request, "build_opener", return_value=self.opener)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.tokens = Mock(return_value="private-token")
        self.mail = a.GraphMailbox(self.tokens, timeout=3)

    def fake(self, status, value=None, raw=None):
        self.opener.open.return_value = FakeResponse(status, value, raw)

    def request(self):
        return self.opener.open.call_args.args[0]

    def test_read_first_page_and_get_encoded_id(self):
        self.fake(200, {"value": [{"id": "1"}], "@odata.nextLink": "https://untrusted.invalid"})
        self.assertEqual(self.mail.list_inbox(limit=2), [{"id": "1"}])
        req = self.request()
        self.assertEqual(req.get_method(), "GET")
        self.assertTrue(req.full_url.startswith("https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?"))
        self.assertEqual(req.get_header("Authorization"), "Bearer private-token")
        self.assertEqual(self.opener.open.call_args.kwargs["timeout"], 3)
        self.assertEqual(self.opener.open.call_count, 1)
        self.fake(200, {"id": "a/b"})
        self.assertEqual(self.mail.get_message("a/b"), {"id": "a/b"})
        self.assertTrue(self.request().full_url.endswith("/messages/a%2Fb"))
        for invalid in ("", ".", ".."): 
            with self.assertRaises(ValueError):
                self.mail.get_message(invalid)

    def test_create_draft_sends_only_explicit_data(self):
        self.fake(201, {"id": "draft"})
        result = self.mail.create_draft(to=["x@example.test"], subject="subject", body="body")
        self.assertEqual(result, {"id": "draft"})
        req = self.request()
        self.assertEqual(req.get_method(), "POST")
        self.assertTrue(req.full_url.endswith("/me/messages"))
        self.assertEqual(json.loads(req.data), {"subject": "subject", "body": {"contentType": "Text", "content": "body"}, "toRecipients": [{"emailAddress": {"address": "x@example.test"}}]})

    def test_send_is_gated_before_token_or_network(self):
        for value in (False, None, 1, "true"):
            with self.assertRaises(ValueError):
                self.mail.send_draft("id", confirm=value)
        self.tokens.assert_not_called()
        self.opener.open.assert_not_called()
        self.fake(202)
        self.assertIsNone(self.mail.send_draft("id", confirm=True))
        self.assertEqual(self.request().get_method(), "POST")
        self.assertTrue(self.request().full_url.endswith("/messages/id/send"))
        self.assertIsNone(self.request().data)

    def test_http_errors_do_not_expose_content(self):
        for code in (401, 403, 500, 302):
            self.opener.open.side_effect = urllib.error.HTTPError("https://secret", code, "private-token", {}, io.BytesIO(b"secret body"))
            with self.assertRaises(a.AdapterError) as caught:
                self.mail.get_message("id")
            self.assertIn(str(code), str(caught.exception))
            self.assertNotIn("secret", str(caught.exception))
            self.assertNotIn("private-token", str(caught.exception))
        self.assertIsNone(a._NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.invalid"))

    def test_timeouts_and_ambiguous_mutation_failures(self):
        for error in (TimeoutError("secret"), urllib.error.URLError(TimeoutError("secret"))):
            self.opener.open.side_effect = error
            with self.assertRaisesRegex(a.AdapterTimeout, "outcome may be unknown") as caught:
                self.mail.send_draft("id", confirm=True)
            self.assertNotIn("secret", str(caught.exception))
        self.opener.open.side_effect = urllib.error.URLError("private-token")
        with self.assertRaises(a.AdapterError) as caught:
            self.mail.create_draft(to=["x"], subject="", body="")
        self.assertNotIn("private-token", str(caught.exception))
        self.opener.open.side_effect = RuntimeError("private-token")
        with self.assertRaises(a.AdapterError) as caught:
            self.mail.get_message("id")
        self.assertNotIn("private-token", str(caught.exception))

    def test_response_validation(self):
        for raw in (b"not json", b"[]", b'{"other":1}'):
            self.fake(200, raw=raw)
            with self.assertRaises(a.AdapterError):
                self.mail.list_inbox()
        self.fake(200, raw=b"x" * (a.GraphMailbox._MAX_RESPONSE + 1))
        with self.assertRaisesRegex(a.AdapterError, "size limit"):
            self.mail.get_message("id")

    def test_token_failure_and_input_validation(self):
        self.tokens.side_effect = RuntimeError("private-token")
        with self.assertRaises(a.AdapterError) as caught:
            self.mail.get_message("id")
        self.assertNotIn("private-token", str(caught.exception))
        self.opener.open.assert_not_called()
        for limit in (0, 51, True):
            with self.assertRaises(ValueError):
                self.mail.list_inbox(limit=limit)
        with self.assertRaises(ValueError):
            self.mail.create_draft(to=[], subject="", body="")
        with self.assertRaises(ValueError):
            a.GraphMailbox(lambda: "x", timeout=float("inf"))


class EdgeSessionTests(unittest.TestCase):
    def test_selenium_service_gets_allowlisted_environment(self):
        selenium = types.ModuleType("selenium")
        selenium.__path__ = []
        webdriver = types.ModuleType("selenium.webdriver")
        webdriver.__path__ = []
        edge = types.ModuleType("selenium.webdriver.edge")
        edge.__path__ = []
        service_module = types.ModuleType("selenium.webdriver.edge.service")
        driver, service, options = Mock(), Mock(), Mock()
        webdriver.Edge = Mock(return_value=driver)
        webdriver.EdgeOptions = Mock(return_value=options)
        service_module.Service = Mock(return_value=service)
        selenium.webdriver = webdriver
        modules = {
            "selenium": selenium, "selenium.webdriver": webdriver,
            "selenium.webdriver.edge": edge,
            "selenium.webdriver.edge.service": service_module,
        }
        parent_env = {
            "SystemRoot": r"C:\Windows",
            "PATH": r"C:\Windows\System32",
            "TEMP": r"C:\Temp",
            "USERPROFILE": r"C:\Users\Example",
            "WINDOWS_CONTROL_GRAPH_ACCESS_TOKEN": "dummy-graph-token",
            "AWS_SECRET_ACCESS_KEY": "dummy-aws-secret",
            "CUSTOM_PASSWORD": "dummy-password",
            "HTTPS_PROXY": "http://dummy-user:dummy-password@proxy.invalid",
            "UNRECOGNIZED_SETTING": "dummy-unknown",
        }
        with patch.dict("sys.modules", modules), patch.dict(a.os.environ, parent_env, clear=True), \
                patch.object(a.os.path, "isabs", return_value=True), \
                patch.object(a.os.path, "isfile", return_value=True):
            session = a.EdgeSession()
            session.start("driver")
            kwargs = service_module.Service.call_args.kwargs
            self.assertEqual(kwargs["executable_path"], "driver")
            child_env = {key.upper(): value for key, value in kwargs["env"].items()}
            self.assertEqual(child_env, {
                "SYSTEMROOT": r"C:\Windows",
                "PATH": r"C:\Windows\System32",
                "TEMP": r"C:\Temp",
                "USERPROFILE": r"C:\Users\Example",
            })
            self.assertEqual(a.os.environ["WINDOWS_CONTROL_GRAPH_ACCESS_TOKEN"], "dummy-graph-token")
            webdriver.Edge.assert_called_once_with(service=service, options=options)
            driver.set_page_load_timeout.assert_called_once_with(15)
            session.close()
            driver.quit.assert_called_once()

    def test_empty_allowlist_fails_closed(self):
        # Selenium Service can interpret env={} as "inherit the parent".
        with patch.dict(a.os.environ, {"WINDOWS_CONTROL_GRAPH_ACCESS_TOKEN": "dummy"}, clear=True):
            with self.assertRaises(a.AdapterError):
                a._edge_child_environment()

    def test_all_session_operations_and_failed_start_cleanup(self):
        from unittest.mock import Mock, patch
        from app_adapters import EdgeSession, AdapterError
        driver = Mock()
        driver.title = "Example"
        element = driver.find_element.return_value
        element.text = "some text"
        session = EdgeSession(driver_factory=lambda path: driver)
        with patch("app_adapters.os.path.isabs", return_value=True), patch("app_adapters.os.path.isfile", return_value=True):
            session.start("driver")
            session.navigate("https://example.test/")
            self.assertEqual(session.page_title(), "Example")
            self.assertEqual(session.text("#field", max_chars=4), "some")
            session.click("#field")
            session.set_value("#field", "new")
            element.click.assert_called_once()
            element.clear.assert_called_once()
            element.send_keys.assert_called_once_with("new")
            session.close()
            driver.quit.assert_called_once()
            broken = Mock()
            broken.set_page_load_timeout.side_effect = RuntimeError("private detail")
            with self.assertRaises(AdapterError):
                EdgeSession(driver_factory=lambda path: broken).start("driver")
            broken.quit.assert_called_once()


if __name__ == "__main__":
    unittest.main()

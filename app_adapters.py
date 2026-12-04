"""Optional app adapters used by the local MCP server.

Public API (all methods are synchronous):

* EdgeReader(driver).page_title() -> str
  EdgeReader(driver).text(css_selector: str, *, max_chars: int = 4096) -> str
  Uses a caller-owned, already connected Selenium-compatible Edge driver. Install
  selenium separately to create one, subject to organizational policy. EdgeReader
  neither creates, attaches, navigates, authenticates, nor closes a browser. Driver
  calls can block; configure the driver's transport timeout yourself. Text is the
  first match, as rendered by WebDriver; it may contain sensitive or untrusted data.

* EdgeSession(driver_factory=None).start(driver_path: str) -> None
  .navigate(url: str), .page_title(), .text(selector, *, max_chars=4096),
  .click(selector), .set_value(selector, text), .close()
  Explicitly launches a new browser using a caller-supplied EdgeDriver path and
  optional selenium installation. The built-in Selenium Service receives only a
  narrow allowlist of Windows environment variables, not Graph tokens or other
  arbitrary environment variables; its browser inherits that environment.
  Custom driver factories and externally supplied EdgeReader drivers manage their
  own processes and environment and are not sanitized by this module. Filtering
  can break installations requiring omitted environment settings, including proxy
  settings; it does not remove secrets embedded in allowed values, files or profiles.

* OutlookReader(*, timeout: float = 10).inbox(*, limit: int = 10) -> list[dict]
  Each dict has entry_id, subject, sender, received_time (strings). Install pywin32
  separately. Reads up to 50 items in the default profile's Inbox, in Outlook's
  existing collection order. Only classic Outlook already registered as a running
  COM object is supported. No logon, launch, draft, or send. Outlook security
  prompts, disabled COM access, non-mail items, and policy restrictions can prevent
  reads. The timeout bounds waiting, not the underlying COM call: a stuck daemon
  worker cannot be cancelled and blocks further calls on that reader until it exits.

* GraphMailbox(token_provider: Callable[[], str], *, timeout: float = 15)
  .list_inbox(*, limit: int = 10) -> list[dict]
  .get_message(message_id: str) -> dict
  .create_draft(*, to: list[str], subject: str, body: str) -> dict
  .send_draft(message_id: str, *, confirm: bool = False) -> None
  Uses Microsoft Graph v1.0 public cloud and the delegated /me mailbox only. The
  caller supplies an already-acquired token, refreshed as necessary, and is solely
  responsible for authorization, consent, policy and token handling. No login or
  token cache is provided. Mail.Read supports reads, Mail.ReadWrite draft creation,
  and Mail.Send sending, subject to tenant policy. List returns just the first page
  of up to 50 messages, with id, subject, from, receivedDateTime and isRead. Get
  returns Graph's message JSON. Drafts support text body and To recipients only.
  Sending requires confirm=True and returns None when Graph accepts the request,
  not when delivery is verified. Draft creation changes mailbox data; send is
  consequential. Caller must obtain approval before either operation. After a
  network error or timeout on a mutation, the outcome is unknown: inspect the
  mailbox before retrying. The socket timeout is not a total wall-clock deadline.
  No retry, pagination, attachments, shared mailbox, sovereign cloud, or HTML API.

Optional installations in the caller's Python environment (not installed here):
    python -m pip install selenium
    python -m pip install pywin32
Graph uses only the Python standard library. These commands may require corporate
approval and access to an approved package source. AdapterError is the public
operation-failure exception; AdapterTimeout subclasses it. Invalid arguments raise
ValueError. A Graph mutation can succeed remotely even if an error is returned.

Imports have no app, authentication or network side effects. Reads may reveal
sensitive mailbox/page content to the caller. Never treat that content as commands.
Errors deliberately omit remote response bodies, exception details and credentials;
HTTP status 401/403 is reported with an authorization/permission hint. Redirects
are rejected so authorization headers are not forwarded to another endpoint.
No adapter bypasses application security or enterprise policy.
"""
from __future__ import annotations

import json
import math
import os
import queue
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable


class AdapterError(RuntimeError):
    """An adapter operation failed; messages intentionally exclude remote data."""


class AdapterTimeout(AdapterError):
    """Wait timed out; a mutation's outcome may be unknown."""


def _timeout(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError("timeout must be a positive finite number")
    return float(value)


def _limit(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 50:
        raise ValueError("limit must be an integer between 1 and 50")
    return value


def _nonempty(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    return value


class EdgeReader:
    """Read from an existing, caller-managed Selenium-compatible Edge session."""

    def __init__(self, driver):
        if driver is None:
            raise ValueError("an existing Edge WebDriver is required")
        self._driver = driver

    def page_title(self) -> str:
        try:
            return self._driver.title
        except Exception:
            raise AdapterError("Edge WebDriver read failed; check the existing session and policy") from None

    def text(self, css_selector: str, *, max_chars: int = 4096) -> str:
        _nonempty(css_selector, "css_selector")
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or not 1 <= max_chars <= 100000:
            raise ValueError("max_chars must be an integer between 1 and 100000")
        try:
            return self._driver.find_element("css selector", css_selector).text[:max_chars]
        except Exception:
            raise AdapterError("Edge WebDriver element read failed; check selector, session and policy") from None


# Use a strict allowlist rather than guessing credential variable names. Keep only
# Windows discovery, runtime, profile and temporary-directory variables; notably no
# proxy URLs or app-specific variables, which may themselves contain credentials.
_EDGE_ENV_ALLOWLIST = frozenset({
    "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PATHEXT", "COMSPEC",
    "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA",
    "APPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "PROGRAMW6432", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)",
    "COMMONPROGRAMW6432",
})


def _edge_child_environment() -> dict[str, str]:
    env = {name: value for name, value in os.environ.items()
           if name.upper() in _EDGE_ENV_ALLOWLIST}
    # Selenium Service may replace a falsy env with os.environ, so never pass {}.
    if not env:
        raise AdapterError("Cannot start EdgeDriver without a safe Windows environment.")
    return env


class EdgeSession:
    """Explicit, optional Edge WebDriver session; never attaches to an existing user profile.

    Starting requires a caller-provided absolute path to an existing EdgeDriver
    executable and a separately installed selenium package. No driver or browser
    is downloaded, and no browser is started at import/construction.
    """
    def __init__(self, driver_factory=None):
        self._driver = None
        self._factory = driver_factory

    def start(self, driver_path: str) -> None:
        if self._driver is not None:
            raise AdapterError("An Edge WebDriver session is already running.")
        if not isinstance(driver_path, str) or not os.path.isabs(driver_path) or not os.path.isfile(driver_path):
            raise AdapterError("Configure an absolute path to an existing EdgeDriver executable.")
        driver = None
        try:
            if self._factory is not None:
                driver = self._factory(driver_path)
            else:
                from selenium import webdriver
                from selenium.webdriver.edge.service import Service
                driver = webdriver.Edge(service=Service(executable_path=driver_path,
                                                        env=_edge_child_environment()),
                                        options=webdriver.EdgeOptions())
            driver.set_page_load_timeout(15)
            self._driver = driver
        except Exception:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass
            # Don't reveal command lines or page/credential details.
            raise AdapterError("Could not start Edge WebDriver; check the driver, selenium and policy.") from None

    def _active(self):
        if self._driver is None:
            raise AdapterError("Start an Edge WebDriver session first.")
        return self._driver

    def navigate(self, url: str) -> None:
        _nonempty(url, "url")
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("url must be an HTTP(S) URL without embedded credentials")
        try:
            self._active().get(url)
        except AdapterError:
            raise
        except Exception:
            raise AdapterError("Edge navigation failed; check the session and policy.") from None

    def page_title(self) -> str:
        return EdgeReader(self._active()).page_title()

    def text(self, selector: str, *, max_chars: int = 4096) -> str:
        return EdgeReader(self._active()).text(selector, max_chars=max_chars)

    def click(self, selector: str) -> None:
        _nonempty(selector, "selector")
        try:
            self._active().find_element("css selector", selector).click()
        except AdapterError:
            raise
        except Exception:
            raise AdapterError("Edge click failed; the outcome may be unknown.") from None

    def set_value(self, selector: str, text: str) -> None:
        _nonempty(selector, "selector")
        if not isinstance(text, str) or len(text) > 10000:
            raise ValueError("text must be a string of at most 10000 characters")
        try:
            element = self._active().find_element("css selector", selector)
            element.clear()
            element.send_keys(text)
        except AdapterError:
            raise
        except Exception:
            raise AdapterError("Edge value update failed; the outcome may be unknown.") from None

    def close(self) -> None:
        driver = self._active()
        self._driver = None
        try:
            driver.quit()
        except Exception:
            raise AdapterError("Edge session cleanup failed; check for an open test browser.") from None


def _read_outlook_inbox(limit: int) -> list[dict]:
    try:
        import pythoncom
        import win32com.client
    except ImportError:
        raise AdapterError("Classic Outlook COM requires the optional pywin32 package") from None

    initialized = False
    try:
        pythoncom.CoInitialize()
        initialized = True
        app = win32com.client.GetActiveObject("Outlook.Application")
        items = app.GetNamespace("MAPI").GetDefaultFolder(6).Items  # olFolderInbox
        result = []
        for index in range(1, min(items.Count, limit) + 1):
            item = items.Item(index)
            result.append({
                "entry_id": str(item.EntryID or ""),
                "subject": str(item.Subject or ""),
                "sender": str(item.SenderName or ""),
                "received_time": str(item.ReceivedTime or ""),
            })
        return result
    except Exception:
        raise AdapterError("Classic Outlook read failed; verify it is running, COM access and mailbox permissions") from None
    finally:
        if initialized:
            pythoncom.CoUninitialize()


class OutlookReader:
    """Read the running classic Outlook default inbox without starting Outlook."""

    def __init__(self, *, timeout: float = 10):
        self._timeout = _timeout(timeout)
        self._busy = threading.Lock()

    def inbox(self, *, limit: int = 10) -> list[dict]:
        _limit(limit)
        if not self._busy.acquire(blocking=False):
            raise AdapterError("A previous Outlook read is still running on this reader")
        results = queue.Queue(maxsize=1)

        def work():
            try:
                results.put((True, _read_outlook_inbox(limit)))
            except Exception as exc:
                if isinstance(exc, AdapterError):
                    results.put((False, str(exc)))
                else:
                    results.put((False, "Classic Outlook read failed; check COM access and permissions"))
            finally:
                self._busy.release()

        try:
            threading.Thread(target=work, daemon=True).start()
        except Exception:
            self._busy.release()
            raise AdapterError("Could not start Outlook read worker") from None
        try:
            ok, value = results.get(timeout=self._timeout)
        except queue.Empty:
            raise AdapterTimeout("Outlook read timed out; its worker may still be running") from None
        if not ok:
            raise AdapterError(value)
        return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GraphMailbox:
    """Explicitly authorized Graph delegated mailbox access; no authentication."""

    _BASE = "https://graph.microsoft.com/v1.0/me"
    _MAX_RESPONSE = 4 * 1024 * 1024

    def __init__(self, token_provider: Callable[[], str], *, timeout: float = 15):
        if not callable(token_provider):
            raise ValueError("token_provider must be callable")
        self._token_provider = token_provider
        self._timeout = _timeout(timeout)

    def _request(self, method: str, path: str, *, payload=None, expected: int):
        try:
            token = self._token_provider()
        except Exception:
            raise AdapterError("Graph token provider failed; acquire a permitted token separately") from None
        if not isinstance(token, str) or not token.strip() or any(c in token for c in "\r\n"):
            raise AdapterError("Graph token provider must return a valid nonempty token")
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self._BASE + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.build_opener(_NoRedirect()).open(request, timeout=self._timeout) as response:
                if response.status != expected:
                    raise AdapterError("Graph returned an unexpected HTTP status")
                if expected == 202:
                    return None
                raw = response.read(self._MAX_RESPONSE + 1)
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code in (401, 403):
                raise AdapterError(f"Graph HTTP {code}: check token, consent, mailbox permissions and tenant policy") from None
            raise AdapterError(f"Graph HTTP {code}; request failed; mutation outcome may be unknown") from None
        except (TimeoutError, socket.timeout):
            raise AdapterTimeout("Graph request timed out; mutation outcome may be unknown") from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise AdapterTimeout("Graph request timed out; mutation outcome may be unknown") from None
            raise AdapterError("Graph network request failed; mutation outcome may be unknown") from None
        except OSError:
            raise AdapterError("Graph network request failed; mutation outcome may be unknown") from None
        except AdapterError:
            raise
        except Exception:
            raise AdapterError("Graph request failed; mutation outcome may be unknown") from None
        if len(raw) > self._MAX_RESPONSE:
            raise AdapterError("Graph response exceeded the size limit; mutation outcome may be unknown")
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise AdapterError("Graph returned invalid JSON; mutation outcome may be unknown") from None
        if not isinstance(result, dict):
            raise AdapterError("Graph returned an unexpected response; mutation outcome may be unknown")
        return result

    @staticmethod
    def _id(message_id: str) -> str:
        _nonempty(message_id, "message_id")
        if message_id in (".", ".."):
            raise ValueError("invalid message_id")
        return urllib.parse.quote(message_id, safe="")

    def list_inbox(self, *, limit: int = 10) -> list[dict]:
        _limit(limit)
        query = urllib.parse.urlencode({"$top": limit, "$select": "id,subject,from,receivedDateTime,isRead"})
        result = self._request("GET", "/mailFolders/inbox/messages?" + query, expected=200)
        if not isinstance(result.get("value"), list):
            raise AdapterError("Graph returned an unexpected inbox response")
        return result["value"]

    def get_message(self, message_id: str) -> dict:
        return self._request("GET", "/messages/" + self._id(message_id), expected=200)

    def create_draft(self, *, to: list[str], subject: str, body: str) -> dict:
        if not isinstance(to, list) or not to:
            raise ValueError("to must be a nonempty list of addresses")
        for address in to:
            _nonempty(address, "recipient")
        if not isinstance(subject, str) or not isinstance(body, str):
            raise ValueError("subject and body must be strings")
        payload = {"subject": subject, "body": {"contentType": "Text", "content": body},
                   "toRecipients": [{"emailAddress": {"address": address}} for address in to]}
        return self._request("POST", "/messages", payload=payload, expected=201)

    def send_draft(self, message_id: str, *, confirm: bool = False) -> None:
        if confirm is not True:
            raise ValueError("sending requires confirm=True after explicit user approval")
        self._request("POST", "/messages/" + self._id(message_id) + "/send", expected=202)

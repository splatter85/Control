"""Synchronous, observation-scoped Windows UI Automation access.

This module does not implement MCP or screenshots.  Importing it and constructing
``UIAController`` do not contact the desktop or import pywinauto.  Calls that
access the desktop require Windows and a compatible pywinauto/comtypes install.
On first backend use those dependencies initialize COM and may generate or
cache type-library files; that behavior is outside this module's control.

``windows`` and ``observe`` raise ``UIAError`` for backend/window failures,
and ``TypeError`` or ``ValueError`` for invalid arguments.  ``act`` instead
returns a JSON-compatible success or error object; it never returns the input
value.  UIA provider failures are intentionally reported without provider
exception text, which can contain sensitive application data.

UIA is provider-dependent: visibility means the provider's IsOffscreen flag,
not proof that an element is unobscured. Providers can omit controls, fail,
recycle identities, or block indefinitely. Identity checks are best-effort,
not an atomic guarantee against changes immediately before an action. Use on
one thread per controller, in the interactive Windows session; elevated,
secure-desktop, or other-session applications may not be accessible.
Bounds are UIA screen coordinates and may depend on DPI awareness.
"""

from __future__ import annotations

import ctypes
import math
import sys
import threading
import uuid
from dataclasses import dataclass
from typing import Any, Callable


class UIAError(RuntimeError):
    """An expected UIA failure; ``code`` is a stable machine-readable string."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class _Element:
    info: Any
    identity: tuple[Any, ...] | None
    ambiguous: bool = False


def _read(getter: Any, default: Any = None) -> Any:
    """Read an optional UIA property without failing the whole observation."""
    try:
        return getter()
    except Exception:
        return default


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _integer(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return int(value)
    return None


def _bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, (bool, int)):
        return bool(value)
    return None


def _bounds(info: Any) -> dict[str, int] | None:
    try:
        rect = info.rectangle
        return {
            "left": int(rect.left),
            "top": int(rect.top),
            "right": int(rect.right),
            "bottom": int(rect.bottom),
        }
    except Exception:
        return None


def _runtime_id(info: Any) -> tuple[int, ...] | None:
    try:
        # Read directly: some pywinauto versions replace COM errors with 0.
        raw = info.element.GetRuntimeId()
        if raw is None:
            return None
        result = tuple(int(part) for part in raw)
        return result or None
    except Exception:
        return None


def _identity(info: Any) -> tuple[Any, ...] | None:
    """Capture identifying properties without accessing names or values."""
    try:
        element = info.element
        runtime_id = _runtime_id(info)
        pid = int(element.CurrentProcessId)
        if runtime_id is None or pid <= 0:
            return None
        return (
            runtime_id,
            pid,
            int(element.CurrentControlType),
            element.CurrentClassName or "",
            element.CurrentAutomationId or "",
        )
    except Exception:
        return None


def _metadata(info: Any, *, window: bool = False) -> dict[str, Any]:
    """Return only explicit properties; never read Value or Text patterns."""
    password = _bool(_read(lambda: info.element.CurrentIsPassword))
    # A buggy provider might expose a password as its name. Do not even query
    # the name when IsPassword is true or unavailable for an element.
    name = _text(_read(lambda: info.name)) if password is False else None
    visible_flag = _bool(_read(lambda: info.element.CurrentIsOffscreen))
    data = {
        "handle": _integer(_read(lambda: info.handle)),
        "bounds": _bounds(info),
        "process_id": _integer(_read(lambda: info.element.CurrentProcessId)),
        "class_name": _text(_read(lambda: info.element.CurrentClassName)),
        "enabled": _bool(_read(lambda: info.element.CurrentIsEnabled)),
        "visible": None if visible_flag is None else not visible_flag,
    }
    if window:
        data["title"] = name
    else:
        data.update({
            "name": name,
            "role": _text(_read(lambda: info.control_type)),
            "automation_id": _text(_read(lambda: info.element.CurrentAutomationId)),
            "is_password": password,
        })
    return data


# UIA Is*PatternAvailable property IDs. GetCurrentPropertyValueEx with
# ignoreDefaultValue=True distinguishes unavailable/failed queries from False.
_PATTERN_PROPERTIES = {
    "invoke": 30031, "value": 30043, "text": 30040,
    "toggle": 30041, "selection_item": 30036, "expand_collapse": 30028,
    "scroll_item": 30035, "range_value": 30033, "window": 30044,
}
# UIA_ToggleToggleStatePropertyId, read with ignoreDefaultValue=True.
_TOGGLE_STATE_PROPERTY = 30086
_ACTIONS = {
    "invoke": ("iface_invoke", "Invoke"),
    "click": ("iface_invoke", "Invoke"),
    "set_value": ("iface_value", "SetValue"),
    "toggle": ("iface_toggle", "Toggle"),
    "select": ("iface_selection_item", "Select"),
    "expand": ("iface_expand_collapse", "Expand"),
    "collapse": ("iface_expand_collapse", "Collapse"),
    "scroll_into_view": ("iface_scroll_item", "ScrollIntoView"),
    "set_range_value": ("iface_range_value", "SetValue"),
    "minimize": ("iface_window", "SetWindowVisualState"),
    "restore": ("iface_window", "SetWindowVisualState"),
    "maximize": ("iface_window", "SetWindowVisualState"),
    "close": ("iface_window", "Close"),
}


def _pattern_metadata(info: Any) -> dict[str, bool | None]:
    """Probe availability only; never retrieve a pattern's content or state."""
    result = {}
    for name, property_id in _PATTERN_PROPERTIES.items():
        raw = _read(lambda: info.element.GetCurrentPropertyValueEx(property_id, True))
        # Only canonical UIA booleans are conclusive; reserved values are unknown.
        result[name] = bool(raw) if isinstance(raw, (int, bool)) and raw in (0, 1) else None
    return result


def _toggle_state(info: Any, supported: bool | None, password: bool | None) -> str:
    """Read the Toggle pattern property only for known non-password elements."""
    if supported is not True or password is not False:
        return "unknown"
    state = _read(lambda: info.element.GetCurrentPropertyValueEx(_TOGGLE_STATE_PROPERTY, True))
    return _toggle_state_name(state)


def _toggle_state_name(state: Any) -> str:
    """Map only valid UIA ToggleState enum values."""
    # UIA's enum is an integer; booleans, reserved values and failures are not
    # valid states, even though Python bool is an int subclass.
    if not isinstance(state, int) or isinstance(state, bool):
        return "unknown"
    return {0: "off", 1: "on", 2: "indeterminate"}.get(state, "unknown")


class UIAController:
    """Read and act on UIA elements in one interactive Windows session.

    The first call binds this controller to the calling thread. Subsequent calls
    must use the same thread; the object is not thread-safe. Observation IDs are
    opaque and belong only to this controller's latest successful observation.
    Starting a new observation on that thread invalidates earlier IDs, even if
    it fails.
    Dispatching an action also invalidates all IDs, even if the provider fails.
    """

    _MAX_ELEMENTS = 1000
    _MAX_DEPTH = 64
    _MAX_TEXT_LENGTH = 10000

    def __init__(self) -> None:
        """Create a controller without importing pywinauto or touching UIA."""
        self._thread_id: int | None = None
        self._desktop: Any = None
        self._wrapper_class: Any = None
        self._no_pattern_error: Any = None
        self._observation_id: str | None = None
        self._elements: dict[str, _Element] = {}
        self._window_info: Any = None
        self._window_identity: tuple[Any, ...] | None = None
        self._window_handle: int | None = None

    def _check_thread(self) -> None:
        current = threading.get_ident()
        if self._thread_id is None:
            self._thread_id = current
        elif self._thread_id != current:
            raise UIAError("wrong_thread", "Use this controller on its original thread.")

    def _backend(self) -> Any:
        self._check_thread()
        if self._desktop is not None:
            return self._desktop
        if sys.platform != "win32":
            raise UIAError("unavailable", "Windows UI Automation requires Windows.")
        try:
            from pywinauto import Desktop
            from pywinauto.controls.uiawrapper import UIAWrapper
            try:
                from pywinauto.windows.uia_defines import NoPatternInterfaceError
            except ImportError:
                from pywinauto.uia_defines import NoPatternInterfaceError
            desktop = Desktop(backend="uia")
        except Exception:
            raise UIAError(
                "unavailable",
                "Could not initialize pywinauto UIA; check its installation, "
                "dependencies, and Python compatibility.",
            ) from None
        self._desktop = desktop
        self._wrapper_class = UIAWrapper
        self._no_pattern_error = NoPatternInterfaceError
        return desktop

    def _invalidate(self) -> None:
        self._observation_id = None
        self._elements = {}
        self._window_info = None
        self._window_identity = None
        self._window_handle = None

    def _window_wrappers(self) -> list[Any]:
        desktop = self._backend()
        try:
            return desktop.windows(visible_only=False)
        except Exception:
            raise UIAError("provider_error", "Could not enumerate UIA windows.") from None

    @staticmethod
    def _foreground_handle() -> int:
        try:
            get_foreground = ctypes.windll.user32.GetForegroundWindow
            get_foreground.argtypes = []
            get_foreground.restype = ctypes.c_void_p
            handle = get_foreground()
        except Exception:
            raise UIAError("provider_error", "Could not determine the foreground window.") from None
        if not handle:
            raise UIAError("window_not_found", "There is no foreground window.")
        return int(handle)

    @staticmethod
    def _native_visible_and_minimized(handle: int) -> bool:
        """Check native window state only; never change focus or send input."""
        try:
            user32 = ctypes.windll.user32
            visible, iconic = user32.IsWindowVisible, user32.IsIconic
            for function in (visible, iconic):
                function.argtypes = [ctypes.c_void_p]
                function.restype = ctypes.c_int
            if not visible(handle) or not iconic(handle):
                return False
            # A WS_VISIBLE window can still be hidden by DWM cloaking.
            get_attribute = ctypes.windll.dwmapi.DwmGetWindowAttribute
            get_attribute.argtypes = [
                ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint
            ]
            get_attribute.restype = ctypes.c_long
            cloaked = ctypes.c_uint()
            status = get_attribute(handle, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
            return status == 0 and cloaked.value == 0
        except Exception:
            return False

    def _is_visible_minimized_root(self, root: Any, handle: int) -> bool:
        """Fail closed unless both native state and the UIA provider agree."""
        if not self._native_visible_and_minimized(handle):
            return False
        try:
            pattern = self._pattern(self._wrapper_class(root), "iface_window")
            state = pattern.CurrentWindowVisualState
            return isinstance(state, int) and not isinstance(state, bool) and state == 2
        except Exception:
            return False

    def _find_window(self, handle: int) -> Any:
        matches = []
        for wrapper in self._window_wrappers():
            info = _read(lambda: wrapper.element_info)
            if info is not None and _integer(_read(lambda: info.handle)) == handle:
                matches.append(info)
        if not matches:
            raise UIAError("window_not_found", "The top-level window was not found.")
        if len(matches) != 1:
            raise UIAError("ambiguous_window", "More than one window has this handle.")
        return matches[0]

    def windows(self) -> list[dict[str, Any]]:
        """List accessible top-level windows, including hidden ones.

        Each item has ``handle``, ``title``, ``bounds`` (left/top/right/bottom),
        ``process_id``, ``class_name``, ``enabled``, and ``visible``. Bounds are
        screen coordinates. Unavailable properties are null; windows without
        a usable native handle are skipped.
        Titles are null if the password property is true or unavailable.
        Raises ``UIAError`` on initialization, enumeration, or thread failure.
        """
        result = []
        for wrapper in self._window_wrappers():
            info = _read(lambda: wrapper.element_info)
            if info is None:
                continue
            data = _metadata(info, window=True)
            if data["handle"]:
                result.append(data)
        return result

    def observe(self, handle: int | None = None, max_elements: int = 100) -> dict[str, Any]:
        """Observe the foreground or explicitly identified top-level window.

        ``handle`` is a positive integer or None; ``max_elements`` is 1..1000.
        The result contains ``observation_id``, ``window``, ``elements``,
        ``scanned``, ``truncated``, and ``incomplete``. Elements include the
        window itself and visible descendants in depth-first order, each with
        a unique ``id``, name, role, bounds, enabled state, and other metadata.
        ``actionable`` only indicates that identity is usable and unambiguous;
        it does not promise a supported action. ``supported_patterns`` maps
        relevant UIA pattern names to true, false, or null (unknown); it does
        not imply the element is actionable or that a particular operation will
        succeed. ``toggle_state`` is "off", "on", "indeterminate", or
        "unknown"; it is read only when Toggle is reported supported and the
        element is known not to be a password. Unsupported, inaccessible,
        malformed, or password/unknown-password states are "unknown". This is
        a snapshot, not an atomic promise about a subsequent toggle operation.
        Password/unknown-password names are omitted (null), and no value or
        text pattern is ever read.

        Traversal visits at most max(100, 20 * max_elements), capped at 10000,
        with depth capped at 64. ``truncated`` means traversal was stopped at a
        limit, possibly exactly at the end. ``incomplete`` signals a detected
        provider failure; providers can also silently omit elements. Hidden
        windows produce no elements. An offscreen root is included alone only
        if native visibility and minimized state and UIA Window state agree;
        it can then be restored. Raises ``UIAError``, ``TypeError``, or
        ``ValueError``; an attempted observation on the owning thread
        invalidates old IDs.
        """
        self._check_thread()
        self._invalidate()
        if handle is not None:
            if not isinstance(handle, int) or isinstance(handle, bool):
                raise TypeError("handle must be an integer or None")
            if handle <= 0:
                raise ValueError("handle must be positive")
        if not isinstance(max_elements, int) or isinstance(max_elements, bool):
            raise TypeError("max_elements must be an integer")
        if not 1 <= max_elements <= self._MAX_ELEMENTS:
            raise ValueError("max_elements must be between 1 and 1000")

        self._backend()
        chosen_handle = handle if handle is not None else self._foreground_handle()
        root = self._find_window(chosen_handle)
        window_data = _metadata(root, window=True)
        observation_id = uuid.uuid4().hex
        result: dict[str, Any] = {
            "observation_id": observation_id,
            "window": window_data,
            "elements": [],
            "scanned": 0,
            "truncated": False,
            "incomplete": False,
        }
        records: dict[str, _Element] = {}
        by_runtime_id: dict[tuple[int, ...], list[str]] = {}
        visited: set[tuple[int, ...]] = set()
        duplicates: set[tuple[int, ...]] = set()
        budget = min(10000, max(100, max_elements * 20))
        root_identity = _identity(root)

        # Keep iterators rather than materializing the entire UIA tree.
        stack: list[tuple[Any, int]] = [(iter((root,)), 0)]
        minimized_root_only = False
        if window_data["visible"] is not True:
            if window_data["visible"] is None:
                result["incomplete"] = True
                stack.clear()
            elif self._is_visible_minimized_root(root, chosen_handle):
                minimized_root_only = True
            else:
                stack.clear()
        while stack:
            if result["scanned"] >= budget or len(result["elements"]) >= max_elements:
                result["truncated"] = True
                break
            iterator, depth = stack[-1]
            try:
                info = next(iterator)
            except StopIteration:
                stack.pop()
                continue
            except Exception:
                result["incomplete"] = True
                stack.pop()
                continue
            result["scanned"] += 1
            runtime_id = _runtime_id(info)
            is_duplicate = runtime_id is not None and runtime_id in visited
            if runtime_id is not None:
                if is_duplicate:
                    duplicates.add(runtime_id)
                visited.add(runtime_id)
            visible = _bool(_read(lambda: info.element.CurrentIsOffscreen))
            if visible is None:
                result["incomplete"] = True
            elif not visible or (minimized_root_only and depth == 0 and visible is True):
                element_id = f"{observation_id}:{len(result['elements']) + 1}"
                identity = _identity(info)
                record = _Element(info, identity, ambiguous=is_duplicate)
                records[element_id] = record
                data = _metadata(info)
                data["supported_patterns"] = _pattern_metadata(info)
                data["toggle_state"] = _toggle_state(
                    info, data["supported_patterns"]["toggle"], data["is_password"]
                )
                data["id"] = element_id
                data["actionable"] = identity is not None and root_identity is not None
                result["elements"].append(data)
                if runtime_id is not None:
                    by_runtime_id.setdefault(runtime_id, []).append(element_id)
            if minimized_root_only:
                # No descendant of a minimized window is admitted.
                continue
            if is_duplicate:
                # A duplicate may be a cycle or a faulty provider. Avoid following it.
                result["incomplete"] = True
                continue
            if depth >= self._MAX_DEPTH:
                result["truncated"] = True
                continue
            try:
                stack.append((iter(info.iter_children()), depth + 1))
            except Exception:
                result["incomplete"] = True

        for runtime_id, ids in by_runtime_id.items():
            if runtime_id in duplicates:
                for element_id in ids:
                    records[element_id].ambiguous = True
        for data in result["elements"]:
            if records[data["id"]].ambiguous:
                data["actionable"] = False

        self._observation_id = observation_id
        self._elements = records
        self._window_info = root
        self._window_identity = root_identity
        self._window_handle = chosen_handle
        return result

    def _validate_live(self, record: _Element, *, action: str | None = None) -> None:
        if record.ambiguous:
            raise UIAError("ambiguous_element", "The provider returned a duplicate element identity.")
        if record.identity is None or self._window_identity is None:
            raise UIAError("identity_unavailable", "The element cannot be identified safely.")
        try:
            root = self._find_window(self._window_handle)
        except UIAError as exc:
            if exc.code in ("window_not_found", "ambiguous_window"):
                raise UIAError("stale_element", "The observed window is no longer uniquely available.") from exc
            raise
        try:
            if (
                _identity(root) != self._window_identity
                or not (root == self._window_info)
                or _identity(record.info) != record.identity
            ):
                raise UIAError("stale_element", "The observed element or window has changed.")
            # Check the current ancestry rather than re-resolving by name/ID.
            current = record.info
            for _ in range(self._MAX_DEPTH + 1):
                if current == root:
                    break
                current = current.parent
                if current is None:
                    raise UIAError("stale_element", "The element is no longer in the observed window.")
            else:
                raise UIAError("stale_element", "The element's current ancestry could not be verified.")
            root_offscreen = _bool(root.element.CurrentIsOffscreen)
            element_offscreen = _bool(record.info.element.CurrentIsOffscreen)
            minimized_restore = (
                action == "restore"
                and record.info == root
                and root_offscreen is True
                and element_offscreen is True
                and self._is_visible_minimized_root(root, self._window_handle)
            )
            if (
                ((root_offscreen is not False or element_offscreen is not False)
                 and not minimized_restore)
                or _bool(record.info.element.CurrentIsEnabled) is not True
            ):
                raise UIAError("not_actionable", "The window or element is offscreen, disabled, or unavailable.")
        except UIAError:
            raise
        except Exception as exc:
            raise UIAError("stale_element", "The observed element is no longer available.") from exc

    def _record_for(self, element_id: str, *, action: str | None = None) -> _Element:
        if not isinstance(element_id, str) or not element_id:
            raise UIAError("invalid_argument", "element_id must be a nonempty string.")
        record = self._elements.get(element_id)
        if record is None:
            prefix, separator, _ = element_id.partition(":")
            if separator and len(prefix) == 32 and prefix != self._observation_id:
                raise UIAError("stale_element", "The element ID is from an expired observation.")
            raise UIAError("unknown_element", "The element ID is not in the current observation.")
        self._validate_live(record, action=action)
        return record

    def _pattern(self, wrapper: Any, attribute: str) -> Any:
        try:
            pattern = getattr(wrapper, attribute)
        except self._no_pattern_error as exc:
            raise UIAError("unsupported_action", "The element does not support this UIA pattern.") from exc
        if pattern is None:
            raise UIAError("unsupported_action", "The element does not support this UIA pattern.")
        return pattern

    def _check_cancel(
        self, should_cancel: Callable[[], bool] | None, element_id: str, record: _Element
    ) -> None:
        if should_cancel is None:
            return
        try:
            cancelled = should_cancel()
        except BaseException:
            # Include cancellation exceptions derived directly from BaseException.
            raise UIAError("cancellation_check_failed", "The cancellation check failed; no action was sent.") from None
        if type(cancelled) is not bool:
            raise UIAError("cancellation_check_failed", "The cancellation check did not return a boolean; no action was sent.")
        if cancelled:
            raise UIAError("cancelled", "The request was cancelled; no action was sent.")
        if self._elements.get(element_id) is not record:
            raise UIAError("stale_element", "The element ID changed during the cancellation check.")

    def act(
        self,
        element_id: str,
        action: str,
        value: str | int | float | None = None,
        *,
        should_cancel: Callable[[], bool] | None = None,
        expected_toggle_state: str | None = None,
    ) -> dict[str, Any]:
        """Perform a UIA-only action on an element from the latest observation.

        Actions: invoke/click (Invoke aliases), set_value (string), toggle,
        select, expand, collapse, scroll_into_view, set_focus, set_range_value
        (finite number), minimize, restore, maximize and close. Window actions
        require the selected element's Window pattern. Minimize/maximize also
        require the corresponding capability. Range values must be writable and
        within the provider's finite minimum/maximum. Focus uses UIA SetFocus,
        not pywinauto's focus/foreground or physical-input fallback.

        For toggle only, ``expected_toggle_state`` may be "on" or "off": the
        live pattern state must match that expected *current* state. Protected
        or unknown-password elements cannot use this state-reading precondition.
        Unknown/indeterminate states and mismatches fail without dispatch. This
        is a best-effort check, not an atomic compare-and-toggle; the state may
        change again before the provider handles Toggle.

        Returns the original JSON-compatible success/error shape; never returns
        the supplied value. All IDs are invalidated after a dispatched operation,
        including provider failure. Pre-dispatch rejection retains IDs. Optional
        ``should_cancel`` is called on the controller thread immediately before
        dispatch, after provider validation; it must return a bool. True returns
        ``cancelled``; a callback exception or non-bool result returns
        ``cancellation_check_failed``. Neither dispatches nor itself invalidates
        IDs. For a guarded toggle it is also called before the state query and
        again afterwards. The callback should be fast and must not reenter the controller.
        Cancellation after this check cannot prevent an operation already being
        dispatched. Providers can change after validation or act before
        reporting failure; never retry automatically. Offscreen elements remain
        non-actionable except restore on the observed root when it is
        demonstrably visible and minimized.
        """
        try:
            self._check_thread()
            if should_cancel is not None and not callable(should_cancel):
                raise UIAError("invalid_argument", "should_cancel must be callable or None.")
            if not isinstance(action, str) or (action not in _ACTIONS and action != "set_focus"):
                raise UIAError("invalid_argument", "Unsupported action name.")
            if expected_toggle_state is not None and (
                action != "toggle"
                or type(expected_toggle_state) is not str
                or expected_toggle_state not in ("on", "off")
            ):
                raise UIAError("invalid_argument", "expected_toggle_state must be 'on' or 'off' and is only accepted for toggle.")
            if action == "set_value":
                if not isinstance(value, str):
                    raise UIAError("invalid_argument", "set_value requires a string value.")
            elif action == "set_range_value":
                if not isinstance(value, (int, float)) or isinstance(value, bool):
                    raise UIAError("invalid_argument", "set_range_value requires a finite number.")
                try:
                    value = float(value)
                except (ValueError, OverflowError):
                    raise UIAError("invalid_argument", "set_range_value requires a finite number.") from None
                if not math.isfinite(value):
                    raise UIAError("invalid_argument", "set_range_value requires a finite number.")
            elif value is not None:
                raise UIAError("invalid_argument", "value is only accepted for set_value or set_range_value.")

            record = self._record_for(element_id, action=action)
            args: tuple[Any, ...] = ()
            if action == "set_focus":
                if _bool(_read(lambda: record.info.element.CurrentIsKeyboardFocusable)) is not True:
                    raise UIAError("not_actionable", "The element is not keyboard focusable or its state is unavailable.")
                operation = record.info.element.SetFocus
            else:
                wrapper = self._wrapper_class(record.info)
                attribute, method = _ACTIONS[action]
                pattern = self._pattern(wrapper, attribute)
                if action in ("set_value", "set_range_value"):
                    if _bool(pattern.CurrentIsReadOnly) is not False:
                        raise UIAError("not_actionable", "The value is read-only or its state is unavailable.")
                    if action == "set_range_value":
                        minimum, maximum = float(pattern.CurrentMinimum), float(pattern.CurrentMaximum)
                        if not math.isfinite(minimum) or not math.isfinite(maximum) or minimum > maximum:
                            raise UIAError("not_actionable", "The range bounds are unavailable or invalid.")
                        if not minimum <= value <= maximum:
                            raise UIAError("invalid_argument", "The value is outside the supported range.")
                    args = (value,)
                elif action in ("minimize", "maximize"):
                    capability = "CurrentCanMinimize" if action == "minimize" else "CurrentCanMaximize"
                    if _bool(getattr(pattern, capability)) is not True:
                        raise UIAError("not_actionable", "The window does not support the requested state.")
                    args = (2 if action == "minimize" else 1,)
                elif action == "restore":
                    args = (0,)
                operation = getattr(pattern, method)
            if expected_toggle_state is not None:
                self._check_cancel(should_cancel, element_id, record)
                if _bool(_read(lambda: record.info.element.CurrentIsPassword)) is not False:
                    raise UIAError("protected_element", "Toggle state cannot be read from a password or unknown-password element.")
                state = _toggle_state_name(_read(lambda: pattern.CurrentToggleState))
                if state not in ("on", "off"):
                    raise UIAError("toggle_state_unavailable", "The live toggle state is unknown or indeterminate; no action was sent.")
                if state != expected_toggle_state:
                    raise UIAError("toggle_state_changed", "The live toggle state differs from the expected state; no action was sent.")
            self._check_cancel(should_cancel, element_id, record)
            try:
                operation(*args)
            finally:
                self._invalidate()
            return {"ok": True, "element_id": element_id, "action": action}
        except UIAError as exc:
            return {"ok": False, "error": {"code": exc.code, "message": str(exc)}}
        except Exception:
            return {
                "ok": False,
                "error": {"code": "provider_error", "message": "The UIA operation failed; its outcome may be unknown."},
            }

    def read_text(self, element_id: str, max_length: int = 1000) -> dict[str, Any]:
        """Explicitly read bounded text from one live, non-password element.

        max_length is 1..10000 Python characters. Text pattern is preferred,
        requesting max_length+1 from UIA to detect truncation; if unsupported,
        Value is used. UIA Value has no bounded retrieval API: the provider's
        entire value may be transferred into this process before slicing. A
        provider may also ignore Text's requested limit. This method never reads
        names as a fallback, never focuses the element, and does not invalidate
        observation IDs. Password state is checked live and must be explicitly
        false. Providers can misreport password state or expose descendant text.

        Success includes text, source ("text" or "value"), and truncated; errors
        have the same shape as act and never contain provider exception text.
        """
        try:
            self._check_thread()
            if not isinstance(max_length, int) or isinstance(max_length, bool) or not 1 <= max_length <= self._MAX_TEXT_LENGTH:
                raise UIAError("invalid_argument", "max_length must be an integer between 1 and 10000.")
            record = self._record_for(element_id)
            if _bool(_read(lambda: record.info.element.CurrentIsPassword)) is not False:
                raise UIAError("protected_element", "Text cannot be read from password or unknown-password elements.")
            wrapper = self._wrapper_class(record.info)
            try:
                pattern = self._pattern(wrapper, "iface_text")
            except UIAError as exc:
                if exc.code != "unsupported_action":
                    raise
                pattern = self._pattern(wrapper, "iface_value")
                source = "value"
                text = pattern.CurrentValue
            else:
                source = "text"
                text = pattern.DocumentRange.GetText(max_length + 1)
            if not isinstance(text, str):
                raise UIAError("provider_error", "The UIA provider did not return text.")
            return {"ok": True, "element_id": element_id, "text": text[:max_length],
                    "source": source, "truncated": len(text) > max_length}
        except UIAError as exc:
            return {"ok": False, "error": {"code": exc.code, "message": str(exc)}}
        except Exception:
            return {"ok": False, "error": {"code": "provider_error", "message": "The UIA text read failed."}}

"""Mock-only tests for UIAController; never contacts the desktop."""
import math
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import uia_backend
from uia_backend import UIAController, _PATTERN_PROPERTIES, _TOGGLE_STATE_PROPERTY


class NoPattern(Exception):
    pass


class Element:
    def __init__(self, runtime_id):
        self.runtime_id = runtime_id
        self.CurrentProcessId = 42
        self.CurrentControlType = 50000
        self.CurrentClassName = "class"
        self.CurrentAutomationId = str(runtime_id)
        self.CurrentIsPassword = False
        self.CurrentIsOffscreen = False
        self.CurrentIsEnabled = True
        self.CurrentIsKeyboardFocusable = True
        self.patterns = {}
        self.availability = {}
        self.SetFocus = Mock()

    def GetRuntimeId(self):
        return [self.runtime_id]

    def GetCurrentPropertyValueEx(self, property_id, ignore_default):
        assert ignore_default is True
        result = self.availability.get(property_id, False)
        if isinstance(result, Exception):
            raise result
        return result


class Info:
    def __init__(self, runtime_id, parent=None):
        self.element = Element(runtime_id)
        self.parent = parent
        self.handle = 123 if parent is None else 0
        self.name = "safe name"
        self.control_type = "Control"
        self.rectangle = SimpleNamespace(left=0, top=0, right=5, bottom=5)
        self.children = []
        if parent:
            parent.children.append(self)

    def iter_children(self):
        return iter(self.children)


class Wrapper:
    def __init__(self, info):
        self.element_info = info

    def __getattr__(self, name):
        if name.startswith("iface_"):
            val = self.element_info.element.patterns.get(name)
            if isinstance(val, Exception):
                raise val
            if val is None:
                raise NoPattern()
            return val
        raise AssertionError("unexpected fallback: " + name)


class Tests(unittest.TestCase):
    def setUp(self):
        self.root = Info(1)
        self.child = Info(2, self.root)
        self.controller = UIAController()
        self.controller._desktop = SimpleNamespace(windows=lambda **kw: [Wrapper(self.root)])
        self.controller._wrapper_class = Wrapper
        self.controller._no_pattern_error = NoPattern
        # Native window checks must never contact the real desktop in these tests.
        self.controller._native_visible_and_minimized = Mock(return_value=False)

    def observe(self, child=True):
        result = self.controller.observe(handle=123)
        return result, result["elements"][1 if child else 0]["id"]

    def pattern(self, name, **kwargs):
        pattern = SimpleNamespace(**kwargs)
        self.child.element.patterns["iface_" + name] = pattern
        return pattern

    def assertCode(self, result, code):
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["error"]["code"], code)

    def test_observe_pattern_metadata_uses_only_availability(self):
        element = self.child.element
        element.availability = {
            _PATTERN_PROPERTIES["invoke"]: True,
            _PATTERN_PROPERTIES["value"]: False,
            _PATTERN_PROPERTIES["text"]: RuntimeError("sensitive"),
            _PATTERN_PROPERTIES["toggle"]: object(),
        }
        # Constructing a pattern wrapper or reading Value/Text is forbidden here.
        self.controller._wrapper_class = Mock(side_effect=AssertionError("pattern read"))
        result, _ = self.observe()
        patterns = result["elements"][1]["supported_patterns"]
        self.assertEqual(set(patterns), set(_PATTERN_PROPERTIES))
        self.assertIs(patterns["invoke"], True)
        self.assertIs(patterns["value"], False)
        self.assertIsNone(patterns["text"])
        self.assertIsNone(patterns["toggle"])
        self.assertEqual(result["elements"][1]["toggle_state"], "unknown")
        self.assertTrue(result["elements"][1]["actionable"])
        self.controller._wrapper_class.assert_not_called()

    def test_toggle_state_maps_exact_uia_enum_without_pattern_or_text_reads(self):
        self.child.element.availability[_PATTERN_PROPERTIES["toggle"]] = True
        query = Mock(wraps=self.child.element.GetCurrentPropertyValueEx)
        self.child.element.GetCurrentPropertyValueEx = query
        # No wrapper, text, value, or toggle operation should be touched.
        self.controller._wrapper_class = Mock(side_effect=AssertionError("unexpected wrapper"))
        for value, expected in ((0, "off"), (1, "on"), (2, "indeterminate")):
            with self.subTest(value=value):
                self.child.element.availability[_TOGGLE_STATE_PROPERTY] = value
                query.reset_mock()
                result, _ = self.observe()
                self.assertEqual(result["elements"][1]["toggle_state"], expected)
                query.assert_any_call(_TOGGLE_STATE_PROPERTY, True)
                self.assertEqual(
                    sum(c.args[0] == _TOGGLE_STATE_PROPERTY for c in query.call_args_list), 1
                )
                self.assertEqual(result["elements"][0]["toggle_state"], "unknown")
        self.controller._wrapper_class.assert_not_called()

    def test_toggle_state_invalid_or_unavailable_fails_closed(self):
        self.child.element.availability[_PATTERN_PROPERTIES["toggle"]] = True
        for value in (None, True, False, -1, 3, 0.0, "1", object(), RuntimeError("secret")):
            with self.subTest(value=repr(value)):
                self.child.element.availability[_TOGGLE_STATE_PROPERTY] = value
                result, _ = self.observe()
                self.assertEqual(result["elements"][1]["toggle_state"], "unknown")
                self.assertTrue(result["elements"][1]["supported_patterns"]["toggle"])
                self.assertNotIn("secret", str(result))

    def test_toggle_state_skips_unsupported_and_protected_elements(self):
        query = Mock(wraps=self.child.element.GetCurrentPropertyValueEx)
        self.child.element.GetCurrentPropertyValueEx = query
        self.child.element.availability[_TOGGLE_STATE_PROPERTY] = 1
        for supported, password in (
            (False, False), (None, False), (object(), False),
            (RuntimeError("private"), False), (True, True), (True, None),
        ):
            with self.subTest(supported=repr(supported), password=password):
                self.child.element.availability[_PATTERN_PROPERTIES["toggle"]] = supported
                self.child.element.CurrentIsPassword = password
                query.reset_mock()
                result, _ = self.observe()
                self.assertEqual(result["elements"][1]["toggle_state"], "unknown")
                self.assertNotIn(_TOGGLE_STATE_PROPERTY, [c.args[0] for c in query.call_args_list])
                if password is not False:
                    self.assertIsNone(result["elements"][1]["name"])
        self.child.element.CurrentIsPassword = False
        self.child.element.availability[_PATTERN_PROPERTIES["toggle"]] = True
        result, _ = self.observe()
        self.assertEqual(result["elements"][1]["toggle_state"], "on")

    def test_toggle_state_is_resampled_and_act_still_invalidates_ids(self):
        self.child.element.availability.update({
            _PATTERN_PROPERTIES["toggle"]: True, _TOGGLE_STATE_PROPERTY: 0,
        })
        def toggle():
            self.child.element.availability[_TOGGLE_STATE_PROPERTY] = 1
        operation = Mock(side_effect=toggle)
        self.pattern("toggle", Toggle=operation)
        result, eid = self.observe()
        self.assertEqual(result["elements"][1]["toggle_state"], "off")
        self.assertTrue(self.controller.act(eid, "toggle")["ok"])
        self.assertCode(self.controller.act(eid, "toggle"), "stale_element")
        result, fresh = self.observe()
        self.assertNotEqual(eid, fresh)
        self.assertEqual(result["elements"][1]["toggle_state"], "on")
        operation.assert_called_once_with()

    def test_expected_toggle_state_matching_dispatches_once(self):
        for expected, raw in (("off", 0), ("on", 1)):
            with self.subTest(expected=expected):
                op = Mock()
                pattern = self.pattern("toggle", CurrentToggleState=raw, Toggle=op)
                _, eid = self.observe()
                cancel = Mock(return_value=False)
                result = self.controller.act(eid, "toggle", expected_toggle_state=expected,
                                             should_cancel=cancel)
                self.assertTrue(result["ok"])
                self.assertEqual(cancel.call_count, 2)
                op.assert_called_once_with()
                self.assertCode(self.controller.act(eid, "toggle"), "stale_element")

    def test_expected_toggle_rejects_change_since_observation(self):
        self.child.element.availability.update({
            _PATTERN_PROPERTIES["toggle"]: True, _TOGGLE_STATE_PROPERTY: 0,
        })
        op = Mock()
        pattern = self.pattern("toggle", CurrentToggleState=0, Toggle=op)
        result, eid = self.observe()
        self.assertEqual(result["elements"][1]["toggle_state"], "off")
        # A provider changes after observation but before the guarded act.
        pattern.CurrentToggleState = 1
        result = self.controller.act(eid, "toggle", expected_toggle_state="off")
        self.assertCode(result, "toggle_state_changed")
        op.assert_not_called()
        self.assertIn(eid, self.controller._elements)

    def test_expected_toggle_rejects_unavailable_or_nonbinary_state(self):
        op = Mock()
        pattern = self.pattern("toggle", CurrentToggleState=0, Toggle=op)
        _, eid = self.observe()
        for state in (2, -1, 3, None, True, False, 0.0, "off", object()):
            with self.subTest(state=repr(state)):
                pattern.CurrentToggleState = state
                result = self.controller.act(eid, "toggle", expected_toggle_state="off")
                self.assertCode(result, "toggle_state_unavailable")
                self.assertIn(eid, self.controller._elements)
        class BrokenPattern:
            Toggle = op
            @property
            def CurrentToggleState(self):
                raise RuntimeError("secret")
        self.child.element.patterns["iface_toggle"] = BrokenPattern()
        result = self.controller.act(eid, "toggle", expected_toggle_state="off")
        self.assertCode(result, "toggle_state_unavailable")
        self.assertNotIn("secret", str(result))
        op.assert_not_called()

    def test_expected_toggle_is_validated_before_provider_access(self):
        _, eid = self.observe()
        self.controller._wrapper_class = Mock(side_effect=AssertionError("unexpected provider"))
        callback = Mock(return_value=False)
        for value in ("", "indeterminate", "unknown", "ON", True, 0, [], {}):
            with self.subTest(value=value):
                self.assertCode(self.controller.act(eid, "toggle", expected_toggle_state=value,
                                                    should_cancel=callback), "invalid_argument")
        self.assertCode(self.controller.act(eid, "invoke", expected_toggle_state="off",
                                            should_cancel=callback), "invalid_argument")
        self.assertCode(self.controller.act(eid, "set_focus", expected_toggle_state="on",
                                            should_cancel=callback), "invalid_argument")
        self.controller._wrapper_class.assert_not_called()
        callback.assert_not_called()

    def test_expected_toggle_never_reads_protected_state(self):
        query = Mock(side_effect=AssertionError("protected state read"))
        op = Mock()
        class Pattern:
            Toggle = op
            @property
            def CurrentToggleState(self):
                return query()
        self.child.element.patterns["iface_toggle"] = Pattern()
        _, eid = self.observe()
        for password in (True, None):
            self.child.element.CurrentIsPassword = password
            self.assertCode(self.controller.act(eid, "toggle", expected_toggle_state="on"),
                            "protected_element")
        query.assert_not_called()
        op.assert_not_called()

    def test_expected_toggle_checks_cancellation_after_blocked_state_read(self):
        entered = threading.Event()
        release = threading.Event()
        cancelled = threading.Event()
        op = Mock()
        results = []
        callback_calls = []
        class Pattern:
            Toggle = op
            @property
            def CurrentToggleState(self):
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("test state read timed out")
                return 0
        self.child.element.patterns["iface_toggle"] = Pattern()
        def check_cancel():
            callback_calls.append(cancelled.is_set())
            return callback_calls[-1]
        def worker():
            _, eid = self.observe()
            results.append(self.controller.act(eid, "toggle", expected_toggle_state="off",
                                               should_cancel=check_cancel))
            results.append(eid in self.controller._elements)
        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(entered.wait(3), "state read was not reached")
            cancelled.set()
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(results), 2)
        self.assertCode(results[0], "cancelled")
        self.assertTrue(results[1])
        self.assertEqual(callback_calls, [False, True])
        op.assert_not_called()

    def test_expected_toggle_cancellation_failure_never_dispatches(self):
        reads = Mock(return_value=0)
        op = Mock()
        class Pattern:
            Toggle = op
            @property
            def CurrentToggleState(self):
                return reads()
        self.child.element.patterns["iface_toggle"] = Pattern()
        _, eid = self.observe()
        result = self.controller.act(eid, "toggle", expected_toggle_state="off",
                                     should_cancel=lambda: True)
        self.assertCode(result, "cancelled")
        reads.assert_not_called()
        cancel = Mock(side_effect=[False, RuntimeError("secret")])
        result = self.controller.act(eid, "toggle", expected_toggle_state="off",
                                     should_cancel=cancel)
        self.assertCode(result, "cancellation_check_failed")
        self.assertNotIn("secret", str(result))
        self.assertEqual(cancel.call_count, 2)
        reads.assert_called_once_with()
        op.assert_not_called()
        self.assertIn(eid, self.controller._elements)

    def test_password_names_are_not_read(self):
        class PasswordInfo(Info):
            @property
            def name(self):
                raise AssertionError("name was read")
            @name.setter
            def name(self, value):
                pass
        for status in (True, None):
            with self.subTest(status=status):
                child = PasswordInfo(3, self.root)
                child.element.CurrentIsPassword = status
                result = self.controller.observe(123)
                self.assertIsNone(result["elements"][-1]["name"])
                self.root.children.remove(child)

    def test_all_simple_actions_and_invalidation(self):
        for action, iface, method in [
            ("invoke", "invoke", "Invoke"), ("click", "invoke", "Invoke"),
            ("toggle", "toggle", "Toggle"), ("select", "selection_item", "Select"),
            ("expand", "expand_collapse", "Expand"), ("collapse", "expand_collapse", "Collapse"),
            ("scroll_into_view", "scroll_item", "ScrollIntoView"), ("close", "window", "Close"),
        ]:
            with self.subTest(action=action):
                operation = Mock()
                self.pattern(iface, **{method: operation})
                _, eid = self.observe()
                self.assertEqual(self.controller.act(eid, action), {"ok": True, "element_id": eid, "action": action})
                operation.assert_called_once_with()
                self.assertCode(self.controller.act(eid, action), "stale_element")

    def test_focus_calls_uia_directly_and_checks_focusable(self):
        _, eid = self.observe()
        self.child.element.CurrentIsKeyboardFocusable = False
        self.assertCode(self.controller.act(eid, "set_focus"), "not_actionable")
        self.child.element.SetFocus.assert_not_called()
        self.child.element.CurrentIsKeyboardFocusable = True
        self.assertTrue(self.controller.act(eid, "set_focus")["ok"])
        self.child.element.SetFocus.assert_called_once_with()

    def test_window_states_and_capabilities(self):
        op = Mock()
        pattern = self.pattern("window", SetWindowVisualState=op, CurrentCanMinimize=True, CurrentCanMaximize=True)
        for action, state in [("minimize", 2), ("restore", 0), ("maximize", 1)]:
            _, eid = self.observe()
            self.assertTrue(self.controller.act(eid, action)["ok"])
            op.assert_called_with(state)
        pattern.CurrentCanMinimize = False
        _, eid = self.observe()
        self.assertCode(self.controller.act(eid, "minimize"), "not_actionable")
        self.assertEqual(op.call_count, 3)

    def test_set_value_and_range_validation(self):
        val = self.pattern("value", CurrentIsReadOnly=False, SetValue=Mock())
        _, eid = self.observe()
        self.assertTrue(self.controller.act(eid, "set_value", "")["ok"])
        val.SetValue.assert_called_once_with("")
        rng = self.pattern("range_value", CurrentIsReadOnly=False, CurrentMinimum=-1, CurrentMaximum=10, SetValue=Mock())
        _, eid = self.observe()
        for invalid in (True, "1", None, math.nan, math.inf, 10**500):
            self.assertCode(self.controller.act(eid, "set_range_value", invalid), "invalid_argument")
        self.assertCode(self.controller.act(eid, "set_range_value", 11), "invalid_argument")
        rng.CurrentIsReadOnly = True
        self.assertCode(self.controller.act(eid, "set_range_value", 1), "not_actionable")
        rng.CurrentIsReadOnly = False
        self.assertTrue(self.controller.act(eid, "set_range_value", 1)["ok"])
        rng.SetValue.assert_called_once_with(1.0)

    def test_unsupported_and_provider_failure_are_safe(self):
        _, eid = self.observe()
        self.assertCode(self.controller.act(eid, "toggle"), "unsupported_action")
        self.assertCode(self.controller.act(eid, "invoke", "bad"), "invalid_argument")
        self.pattern("invoke", Invoke=Mock(side_effect=RuntimeError("secret")))
        result = self.controller.act(eid, "invoke")
        self.assertCode(result, "provider_error")
        self.assertNotIn("secret", str(result))
        self.assertCode(self.controller.act(eid, "invoke"), "stale_element")

    def test_cancellation_during_blocked_validation_does_not_invoke(self):
        entered = threading.Event()
        release = threading.Event()
        cancelled = threading.Event()
        operation = Mock()
        self.pattern("invoke", Invoke=operation)
        original_validate = self.controller._validate_live
        results = []

        def blocking_validate(record, *, action=None):
            entered.set()
            if not release.wait(3):
                raise RuntimeError("test validation timed out")
            return original_validate(record, action=action)

        self.controller._validate_live = blocking_validate

        def worker():
            _, eid = self.observe()
            results.append(self.controller.act(eid, "invoke", should_cancel=cancelled.is_set))
            results.append(operation.call_count)
            # Cancellation must not itself expire this observation.
            results.append(self.controller.act(eid, "invoke", should_cancel=lambda: False))

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(entered.wait(3), "validation was not reached")
            cancelled.set()
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(results), 3)
        self.assertCode(results[0], "cancelled")
        self.assertEqual(results[1], 0)
        self.assertTrue(results[2]["ok"])
        operation.assert_called_once_with()

    def test_cancellation_is_checked_after_blocking_pattern_validation(self):
        entered = threading.Event()
        release = threading.Event()
        cancelled = threading.Event()
        operation = Mock()
        results = []

        class BlockingValue:
            @property
            def CurrentIsReadOnly(self):
                entered.set()
                if not release.wait(3):
                    raise RuntimeError("test validation timed out")
                return False
            SetValue = operation

        self.child.element.patterns["iface_value"] = BlockingValue()

        def worker():
            _, eid = self.observe()
            results.append(self.controller.act(eid, "set_value", "sensitive",
                                               should_cancel=cancelled.is_set))

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(entered.wait(3), "pattern validation was not reached")
            cancelled.set()
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(results), 1)
        self.assertCode(results[0], "cancelled")
        operation.assert_not_called()
        self.assertNotIn("sensitive", str(results))

    def test_cancellation_callback_fails_closed_for_invoke_and_focus(self):
        operation = Mock()
        self.pattern("invoke", Invoke=operation)
        _, eid = self.observe()

        class CancellationFailure(BaseException):
            pass

        for action in ("invoke", "set_focus"):
            with self.subTest(action=action):
                self.assertCode(self.controller.act(eid, action, should_cancel=lambda: True), "cancelled")
                for bad in (None, 0, 1, "yes"):
                    self.assertCode(self.controller.act(eid, action, should_cancel=lambda: bad),
                                    "cancellation_check_failed")
                for error in (RuntimeError("secret"), CancellationFailure("secret")):
                    result = self.controller.act(eid, action, should_cancel=Mock(side_effect=error))
                    self.assertCode(result, "cancellation_check_failed")
                    self.assertNotIn("secret", str(result))
                self.assertCode(self.controller.act(eid, action, should_cancel=False), "invalid_argument")
        operation.assert_not_called()
        self.child.element.SetFocus.assert_not_called()
        self.assertTrue(self.controller.act(eid, "set_focus", should_cancel=lambda: False)["ok"])
        self.child.element.SetFocus.assert_called_once_with()
        self.assertCode(self.controller.act(eid, "invoke"), "stale_element")

    def test_cancel_callback_cannot_reuse_replaced_observation(self):
        operation = Mock()
        self.pattern("invoke", Invoke=operation)
        _, eid = self.observe()
        def reobserve():
            self.observe()
            return False
        self.assertCode(self.controller.act(eid, "invoke", should_cancel=reobserve), "stale_element")
        operation.assert_not_called()

    def test_text_preferred_bounded_and_no_invalidation(self):
        get_text = Mock(return_value="abcdef")
        self.pattern("text", DocumentRange=SimpleNamespace(GetText=get_text))
        self.pattern("value", CurrentValue="must not be used")
        _, eid = self.observe()
        result = self.controller.read_text(eid, 3)
        self.assertEqual(result, {"ok": True, "element_id": eid, "text": "abc", "source": "text", "truncated": True})
        get_text.assert_called_once_with(4)
        self.assertTrue(self.controller.read_text(eid, 10)["ok"])

    def test_value_fallback_and_short_results(self):
        self.pattern("value", CurrentValue="abc")
        _, eid = self.observe()
        result = self.controller.read_text(eid, 3)
        self.assertEqual((result["text"], result["source"], result["truncated"]), ("abc", "value", False))
        result = self.controller.read_text(eid, 2)
        self.assertEqual((result["text"], result["truncated"]), ("ab", True))

    def test_text_denies_password_or_unknown_without_pattern_access(self):
        _, eid = self.observe()
        self.controller._wrapper_class = Mock(side_effect=AssertionError("must not read"))
        for state in (True, None):
            self.child.element.CurrentIsPassword = state
            self.assertCode(self.controller.read_text(eid), "protected_element")
        self.controller._wrapper_class.assert_not_called()

    def test_text_errors_do_not_leak_and_no_fallback_after_provider_failure(self):
        self.pattern("text", DocumentRange=SimpleNamespace(GetText=Mock(side_effect=RuntimeError("secret"))))
        self.pattern("value", CurrentValue="hidden")
        _, eid = self.observe()
        result = self.controller.read_text(eid)
        self.assertCode(result, "provider_error")
        self.assertNotIn("secret", str(result))
        for n in (0, -1, 10001, True, 1.5, "3"):
            self.assertCode(self.controller.read_text(eid, n), "invalid_argument")
        self.child.element.patterns.clear()
        self.assertCode(self.controller.read_text(eid), "unsupported_action")

    def test_live_guards_and_expiration(self):
        self.pattern("toggle", Toggle=Mock())
        _, eid = self.observe()
        self.child.element.CurrentProcessId = 100
        self.assertCode(self.controller.act(eid, "toggle"), "stale_element")
        self.assertCode(self.controller.read_text(eid), "stale_element")
        self.child.element.CurrentProcessId = 42
        self.child.parent = None
        self.assertCode(self.controller.act(eid, "toggle"), "stale_element")
        self.child.parent = self.root
        self.child.element.CurrentIsEnabled = False
        self.assertCode(self.controller.act(eid, "toggle"), "not_actionable")
        self.child.element.CurrentIsEnabled = True
        self.observe()
        self.assertCode(self.controller.act(eid, "toggle"), "stale_element")

    def test_duplicate_and_missing_identity(self):
        dup = Info(2, self.root)
        result, eid = self.observe()
        self.assertTrue(result["incomplete"])
        self.assertFalse(result["elements"][1]["actionable"])
        self.assertCode(self.controller.read_text(eid), "ambiguous_element")
        self.root.children.remove(dup)
        self.child.element.GetRuntimeId = lambda: None
        result, eid = self.observe()
        self.assertFalse(result["elements"][1]["actionable"])
        self.assertCode(self.controller.act(eid, "set_focus"), "identity_unavailable")

    def test_window_identity_and_unknown_visibility_are_rechecked(self):
        op = Mock()
        self.pattern("toggle", Toggle=op)
        _, eid = self.observe()
        self.root.element.CurrentAutomationId = "recycled"
        self.assertCode(self.controller.act(eid, "toggle"), "stale_element")
        self.assertCode(self.controller.read_text(eid), "stale_element")
        self.root.element.CurrentAutomationId = "1"
        self.child.element.CurrentIsOffscreen = None
        self.assertCode(self.controller.act(eid, "toggle"), "not_actionable")
        op.assert_not_called()

    def test_capabilities_and_writable_state_fail_closed(self):
        op = Mock()
        window = self.pattern("window", SetWindowVisualState=op, CurrentCanMinimize=None, CurrentCanMaximize=False)
        _, eid = self.observe()
        self.assertCode(self.controller.act(eid, "minimize"), "not_actionable")
        self.assertCode(self.controller.act(eid, "maximize"), "not_actionable")
        op.assert_not_called()
        value = self.pattern("value", CurrentIsReadOnly=None, SetValue=Mock())
        self.assertCode(self.controller.act(eid, "set_value", "secret"), "not_actionable")
        value.SetValue.assert_not_called()
        window.CurrentCanMaximize = True
        self.assertTrue(self.controller.act(eid, "maximize")["ok"])

    def test_observe_failure_invalidates_and_bad_read_does_not_leak(self):
        _, eid = self.observe()
        with self.assertRaises(ValueError):
            self.controller.observe(123, 0)
        self.assertCode(self.controller.read_text(eid), "stale_element")
        self.pattern("text", DocumentRange=SimpleNamespace(GetText=Mock(return_value=None)))
        _, eid = self.observe()
        self.assertCode(self.controller.read_text(eid), "provider_error")

    def test_minimized_root_can_be_observed_and_restored(self):
        operation = Mock()
        self.root.element.patterns["iface_window"] = SimpleNamespace(
            CurrentWindowVisualState=2, SetWindowVisualState=operation
        )
        self.root.element.CurrentIsOffscreen = True
        self.controller._native_visible_and_minimized.return_value = True
        result, eid = self.observe(child=False)
        self.assertEqual(len(result["elements"]), 1)
        self.assertEqual(result["scanned"], 1)
        self.assertIs(result["window"]["visible"], False)
        self.assertIs(result["elements"][0]["visible"], False)
        for action in ("invoke", "click", "toggle", "select", "expand", "collapse",
                       "scroll_into_view", "set_focus", "minimize", "maximize", "close"):
            self.assertCode(self.controller.act(eid, action), "not_actionable")
        self.assertCode(self.controller.act(eid, "set_value", "x"), "not_actionable")
        self.assertCode(self.controller.act(eid, "set_range_value", 2), "not_actionable")
        self.assertCode(self.controller.read_text(eid), "not_actionable")
        self.assertTrue(self.controller.act(eid, "restore")["ok"])
        operation.assert_called_once_with(0)
        self.assertCode(self.controller.act(eid, "restore"), "stale_element")

    def test_native_minimized_check_rejects_hidden_cloaked_or_unknown(self):
        is_visible = Mock(return_value=1)
        is_iconic = Mock(return_value=1)
        cloak = {"value": 0, "status": 0}

        def get_attribute(handle, attribute, output, size):
            self.assertEqual((handle, attribute, size), (123, 14, 4))
            output._obj.value = cloak["value"]
            return cloak["status"]

        get_attribute_mock = Mock(side_effect=get_attribute)
        native = SimpleNamespace(
            user32=SimpleNamespace(IsWindowVisible=is_visible, IsIconic=is_iconic),
            dwmapi=SimpleNamespace(DwmGetWindowAttribute=get_attribute_mock),
        )
        with patch.object(uia_backend.ctypes, "windll", native, create=True):
            self.assertTrue(UIAController._native_visible_and_minimized(123))
            cloak["value"] = 1
            self.assertFalse(UIAController._native_visible_and_minimized(123))
            cloak.update(value=0, status=-1)
            self.assertFalse(UIAController._native_visible_and_minimized(123))
            cloak["status"] = 0
            is_visible.return_value = 0
            self.assertFalse(UIAController._native_visible_and_minimized(123))
            is_visible.return_value = 1
            is_iconic.return_value = 0
            self.assertFalse(UIAController._native_visible_and_minimized(123))
            is_iconic.side_effect = OSError("sensitive")
            self.assertFalse(UIAController._native_visible_and_minimized(123))

    def test_minimized_root_denies_hidden_unknown_or_disagreement(self):
        window = SimpleNamespace(CurrentWindowVisualState=2, SetWindowVisualState=Mock())
        self.root.element.patterns["iface_window"] = window
        self.root.element.CurrentIsOffscreen = True
        result = self.controller.observe(123)
        self.assertEqual(result["elements"], [])
        self.controller._native_visible_and_minimized.return_value = True
        for state in (0, 1, None, True):
            window.CurrentWindowVisualState = state
            self.assertEqual(self.controller.observe(123)["elements"], [])
        del self.root.element.patterns["iface_window"]
        self.assertEqual(self.controller.observe(123)["elements"], [])
        self.root.element.CurrentIsOffscreen = None
        result = self.controller.observe(123)
        self.assertEqual(result["elements"], [])
        self.assertTrue(result["incomplete"])
        window.SetWindowVisualState.assert_not_called()

    def test_minimized_restore_rechecks_state_identity_and_thread(self):
        operation = Mock()
        window = SimpleNamespace(CurrentWindowVisualState=2, SetWindowVisualState=operation)
        self.root.element.patterns["iface_window"] = window
        self.root.element.CurrentIsOffscreen = True
        self.controller._native_visible_and_minimized.return_value = True
        _, eid = self.observe(child=False)
        self.controller._native_visible_and_minimized.return_value = False
        self.assertCode(self.controller.act(eid, "restore"), "not_actionable")
        self.controller._native_visible_and_minimized.return_value = True
        window.CurrentWindowVisualState = 0
        self.assertCode(self.controller.act(eid, "restore"), "not_actionable")
        window.CurrentWindowVisualState = 2
        self.root.element.CurrentIsOffscreen = None
        self.assertCode(self.controller.act(eid, "restore"), "not_actionable")
        self.root.element.CurrentIsOffscreen = True
        self.root.element.CurrentIsEnabled = False
        self.assertCode(self.controller.act(eid, "restore"), "not_actionable")
        self.root.element.CurrentIsEnabled = True
        self.root.element.CurrentAutomationId = "changed"
        self.assertCode(self.controller.act(eid, "restore"), "stale_element")
        self.root.element.CurrentAutomationId = "1"
        results = []
        thread = threading.Thread(target=lambda: results.append(self.controller.act(eid, "restore")))
        thread.start()
        thread.join()
        self.assertCode(results[0], "wrong_thread")
        operation.assert_not_called()
        self.assertTrue(self.controller.act(eid, "restore")["ok"])

    def test_minimized_root_password_and_provider_failure(self):
        operation = Mock(side_effect=RuntimeError("sensitive"))
        self.root.element.patterns["iface_window"] = SimpleNamespace(
            CurrentWindowVisualState=2, SetWindowVisualState=operation
        )
        self.root.element.CurrentIsOffscreen = True
        self.root.element.CurrentIsPassword = True
        self.controller._native_visible_and_minimized.return_value = True
        result, eid = self.observe(child=False)
        self.assertIsNone(result["elements"][0]["name"])
        self.assertIsNone(result["window"]["title"])
        failure = self.controller.act(eid, "restore")
        self.assertCode(failure, "provider_error")
        self.assertNotIn("sensitive", str(failure))
        self.assertCode(self.controller.act(eid, "restore"), "stale_element")

    def test_offscreen_controls_remain_fail_closed(self):
        self.child.element.CurrentIsOffscreen = True
        scroll = Mock()
        self.pattern("scroll_item", ScrollIntoView=scroll)
        result = self.controller.observe(123)
        self.assertEqual(len(result["elements"]), 1)
        self.child.element.CurrentIsOffscreen = False
        _, eid = self.observe()
        self.child.element.CurrentIsOffscreen = True
        self.assertCode(self.controller.act(eid, "scroll_into_view"), "not_actionable")
        scroll.assert_not_called()

    def test_wrong_thread_does_not_invalidate(self):
        _, eid = self.observe()
        results = []
        thread = threading.Thread(target=lambda: results.extend([self.controller.act(eid, "set_focus"), self.controller.read_text(eid)]))
        thread.start()
        thread.join()
        for result in results:
            self.assertCode(result, "wrong_thread")
        self.assertTrue(self.controller.act(eid, "set_focus")["ok"])


if __name__ == "__main__":
    unittest.main()

"""Mock-only tests: these never import the server or access a real desktop."""
import copy
import math
import threading
import unittest
from unittest.mock import Mock, patch

import wait_batch as wb


def observation(n, elements=(), **extra):
    return {"snapshot_id": n, "windows": [], "windows_truncated": False,
            "accessibility": {"elements": list(elements), "truncated": False,
                              "incomplete": False}, **extra}


def element(n, name="Save", **extra):
    return {"id": f"opaque-{n}", "name": name, "role": "Button",
            "actionable": True, **extra}


def result(n, elements=(), status="input_sent", **kwargs):
    return {"action_result": {"status": status, **kwargs},
            "observation": observation(n, elements)}


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, amount):
        self.sleeps.append(amount)
        self.now += amount


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.monotonic = patch.object(wb.time, "monotonic", self.clock.monotonic)
        self.sleep = patch.object(wb.time, "sleep", self.clock.sleep)
        self.monotonic.start()
        self.sleep.start()
        self.addCleanup(self.monotonic.stop)
        self.addCleanup(self.sleep.stop)

    def test_wait_for_window_returns_latest(self):
        first = observation(1, windows=[])
        second = observation(2, windows=[{"title": "Editor", "handle": 42}])
        observe = Mock(side_effect=[first, second])
        got = wb.wait_for_window(observe, {"title": "Editor"}, timeout=1, interval=.2)
        self.assertEqual(got, {"status": "matched", "observation": second, "polls": 2})
        self.assertEqual(self.clock.sleeps, [.2])

    def test_timeout_bounds_polls_and_returns_last_observation(self):
        observe = Mock(side_effect=[observation(1), observation(2), observation(3)])
        got = wb.wait_for_element(observe, {"name": "Missing"}, timeout=.45, interval=.2)
        self.assertEqual(got["status"], "timeout")
        self.assertEqual(got["observation"]["snapshot_id"], 3)
        self.assertIn("Timed out", got["error"])
        self.assertEqual(observe.call_count, 3)
        self.assertAlmostEqual(sum(self.clock.sleeps), .45)
        self.assertTrue(all(x <= .2 for x in self.clock.sleeps))

    def test_zero_timeout_observes_once(self):
        observe = Mock(return_value=observation(1))
        self.assertEqual(wb.wait_for_state(observe, lambda o: True, timeout=0)["status"], "matched")
        self.assertEqual(wb.wait_for_state(observe, lambda o: False, timeout=0)["status"], "timeout")
        self.assertEqual(observe.call_count, 2)
        self.assertEqual(self.clock.sleeps, [])

    def test_callback_finishing_after_deadline_cannot_match(self):
        def slow():
            self.clock.now += 1.1
            return observation(1)
        self.assertEqual(wb.wait_for(slow, lambda o: True, timeout=1)["status"], "timeout")

    def test_change_projection_ignores_volatile_snapshot_ids(self):
        observe = Mock(side_effect=[observation(1, [element(1, "Waiting")]),
                                    observation(2, [element(2, "Waiting")]),
                                    observation(3, [element(3, "Done")])])
        got = wb.wait_for_change(observe, "Waiting", lambda o: o["accessibility"]["elements"][0]["name"])
        self.assertEqual(got["status"], "matched")
        self.assertEqual(got["polls"], 3)

    def test_element_ambiguous_incomplete_and_provider_error_stop(self):
        ambiguous = observation(1, [element(1), element(2)])
        incomplete = observation(2, [element(3)])
        incomplete["accessibility"]["incomplete"] = True
        failed = observation(3, accessibility_error="provider error")
        for state in (ambiguous, incomplete, failed):
            with self.subTest(state=state):
                observe = Mock(return_value=state)
                got = wb.wait_for_element(observe, {"name": "Save"})
                self.assertEqual(got["status"], "error")
                self.assertIs(got["observation"], state)
                observe.assert_called_once()

    def test_window_truncation_and_ambiguity_are_errors(self):
        for extra in ({"windows_truncated": True}, {"windows_error": "failed"},
                      {"windows": [{"title": "X"}, {"title": "X"}]}):
            state = observation(1)
            state.update(extra)
            self.assertEqual(wb.wait_for_window(lambda: state, {"title": "X"})["status"], "error")

    def test_exception_and_invalid_observation_preserve_last_good(self):
        first = observation(1)
        for failure in (RuntimeError("failed"), None):
            observe = Mock(side_effect=[first, failure])
            got = wb.wait_for(observe, lambda o: False)
            self.assertEqual(got["status"], "error")
            self.assertIs(got["observation"], first)
            self.assertEqual(observe.call_count, 2)

    def test_bad_limits_and_selectors_do_not_observe(self):
        observe = Mock()
        for timing in ({"timeout": -1}, {"timeout": 61}, {"timeout": float("nan")},
                       {"interval": 0}, {"interval": 6}, {"timeout": True}):
            with self.subTest(timing=timing), self.assertRaises((ValueError, TypeError)):
                wb.wait_for(observe, lambda o: True, **timing)
        for selector in ({}, {"id": "old"}, {"name": ""}, {"enabled": 1}):
            with self.subTest(selector=selector), self.assertRaises(ValueError):
                wb.wait_for_element(observe, selector)
        observe.assert_not_called()

    def test_wait_timing_exact_bounds_and_invalid_values(self):
        for timeout, interval in ((0, .05), (60, .05), (60, 5), (1, 5)):
            with self.subTest(timeout=timeout, interval=interval):
                observe = Mock(return_value=observation(1))
                got = wb.wait_for(observe, lambda _: True, timeout=timeout, interval=interval)
                self.assertEqual(got["status"], "matched")
                observe.assert_called_once()
        for timing in (
            {"timeout": math.nextafter(0.0, -math.inf)},
            {"timeout": math.nextafter(60.0, math.inf)},
            {"timeout": math.inf}, {"timeout": -math.inf}, {"timeout": "1"},
            {"interval": math.nextafter(.05, 0.0)},
            {"interval": math.nextafter(5.0, math.inf)},
            {"interval": math.nan}, {"interval": math.inf},
            {"interval": False}, {"interval": None},
        ):
            observe, predicate = Mock(), Mock()
            with self.subTest(timing=timing), self.assertRaises((ValueError, TypeError)):
                wb.wait_for(observe, predicate, **timing)
            observe.assert_not_called()
            predicate.assert_not_called()

    def test_wait_deadline_boundaries_and_sleep_is_clipped(self):
        state = observation(1)

        def exact_deadline():
            self.clock.now = 1
            return state

        got = wb.wait_for(exact_deadline, lambda _: True, timeout=1)
        self.assertEqual(got["status"], "matched")
        self.assertIs(got["observation"], state)
        self.clock.now = 0
        observe = Mock(return_value=state)
        got = wb.wait_for(observe, lambda _: False, timeout=.1, interval=5)
        self.assertEqual((got["status"], got["polls"]), ("timeout", 1))
        self.assertIs(got["observation"], state)
        self.assertEqual(self.clock.sleeps, [.1])
        observe.assert_called_once()

    def test_wait_callback_errors_stop_without_retry(self):
        state = observation(1)
        observe = Mock(side_effect=RuntimeError("provider failure"))
        got = wb.wait_for(observe, lambda _: False)
        self.assertEqual((got["status"], got["polls"], got["observation"]), ("error", 0, None))
        self.assertIn("provider failure", got["error"])
        observe.assert_called_once()
        for predicate in (Mock(side_effect=ValueError("bad state")), Mock(return_value=1)):
            with self.subTest(predicate=predicate):
                observe = Mock(return_value=state)
                got = wb.wait_for_state(observe, predicate)
                self.assertEqual((got["status"], got["polls"]), ("error", 1))
                self.assertIs(got["observation"], state)
                observe.assert_called_once()
                predicate.assert_called_once_with(state)
        observe = Mock(return_value=state)
        projection = Mock(side_effect=RuntimeError("projection failed"))
        got = wb.wait_for_change(observe, "old", projection)
        self.assertEqual(got["status"], "error")
        self.assertIn("projection failed", got["error"])
        self.assertIs(got["observation"], state)
        observe.assert_called_once()
        projection.assert_called_once_with(state)

    def test_provider_failure_and_ambiguous_observations_stop_at_latest(self):
        cases = []
        for data in (
            None, {}, {"elements": None}, {"elements": ["invalid"]},
            {"elements": [], "truncated": True}, {"elements": [], "incomplete": True},
            {"elements": [element(2), element(3)]},
        ):
            state = observation(2)
            state["accessibility"] = data
            cases.append((wb.wait_for_element, {"name": "Save"}, state))
        for value in (None, ["invalid"], [{"title": "X"}, {"title": "X"}]):
            state = observation(2)
            state["windows"] = value
            cases.append((wb.wait_for_window, {"title": "X"}, state))
        for method, selector, state in cases:
            with self.subTest(method=method.__name__, state=state):
                first = observation(1)
                observe = Mock(side_effect=[first, state, observation(3)])
                got = method(observe, selector)
                self.assertEqual(got["status"], "error")
                self.assertEqual(got["polls"], 2)
                self.assertIs(got["observation"], state)
                self.assertEqual(observe.call_count, 2)

    def test_selector_values_and_exact_match_types(self):
        for selector in (
            {"handle": 0}, {"handle": True}, {"process_id": -1},
            {"name": "   "}, {"role": None}, {"visible": 1},
            {"is_password": "false"}, {"automation_id": 23}, {1: "x"},
        ):
            observe = Mock()
            with self.subTest(selector=selector), self.assertRaises(ValueError):
                wb.wait_for_element(observe, selector)
            observe.assert_not_called()
        state = observation(1, [element(1, visible=1, process_id=True)])
        for selector in ({"visible": True}, {"process_id": 1}):
            with self.subTest(selector=selector):
                got = wb.wait_for_element(lambda: state, selector, timeout=0)
                self.assertEqual(got["status"], "timeout")


class BatchTests(unittest.TestCase):
    def test_cancel_before_initial_observation(self):
        observe, act = Mock(), Mock()
        should_cancel = Mock(return_value=True)
        got = wb.run_batch(observe, act, [{"action": "key", "key": "TAB"}],
                           should_cancel=should_cancel)
        self.assertEqual((got["status"], got["completed"], got["failed_step"]),
                         ("error", 0, None))
        self.assertIsNone(got["observation"])
        self.assertEqual(got["results"], [])
        self.assertIn("cancelled", got["error"].lower())
        should_cancel.assert_called_once_with()
        observe.assert_not_called()
        act.assert_not_called()

    def test_cancel_after_observation_before_first_step(self):
        state = observation(1, [element(1), element(2)])
        observe, act = Mock(return_value=state), Mock()
        should_cancel = Mock(side_effect=[False, True])
        got = wb.run_batch(observe, act, [{"action": "invoke", "selector": {"name": "Save"}}],
                           should_cancel=should_cancel)
        self.assertEqual((got["status"], got["completed"], got["failed_step"]),
                         ("error", 0, 0))
        self.assertIs(got["observation"], state)
        self.assertIn("cancelled", got["error"].lower())
        self.assertEqual(should_cancel.call_count, 2)
        observe.assert_called_once_with()
        act.assert_not_called()

    def test_cancel_between_steps_preserves_results_and_latest_observation(self):
        latest = result(2, [element(2)])
        observe = Mock(return_value=observation(1, [element(1)]))
        act = Mock(return_value=latest)
        should_cancel = Mock(side_effect=[False, False, True])
        steps = [{"action": "invoke", "selector": {"name": "Save"}}] * 3
        got = wb.run_batch(observe, act, steps, should_cancel=should_cancel)
        self.assertEqual((got["status"], got["completed"], got["failed_step"]),
                         ("error", 1, 1))
        self.assertEqual(got["results"], [latest["action_result"]])
        self.assertIs(got["observation"], latest["observation"])
        self.assertIn("cancelled", got["error"].lower())
        self.assertEqual(should_cancel.call_count, 3)
        observe.assert_called_once()
        act.assert_called_once_with(action="invoke", element_id="opaque-1", snapshot_id=1)

    def test_cancellation_is_request_local_and_inflight_action_is_not_retried(self):
        cancellation = threading.Event()
        entered = threading.Event()
        release = threading.Event()
        output = []
        observe = Mock(return_value=observation(1))

        def blocking_action(**kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test timed out waiting to release action")
            return result(2)

        act = Mock(side_effect=blocking_action)

        def run():
            output.append(wb.run_batch(observe, act, [{"action": "key", "key": "TAB"}] * 2,
                                       should_cancel=cancellation.is_set))

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        try:
            self.assertTrue(entered.wait(5), "mock action was not entered")
            cancellation.set()
        finally:
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(output), 1)
        got = output[0]
        self.assertEqual((got["status"], got["completed"], got["failed_step"]),
                         ("error", 1, 1))
        self.assertEqual(got["observation"]["snapshot_id"], 2)
        self.assertIn("cancelled", got["error"].lower())
        act.assert_called_once_with(action="key", key="TAB", snapshot_id=1)
        # A different request's cancellation state must not inherit the first's.
        other = threading.Event()
        other_act = Mock(return_value=result(2))
        got = wb.run_batch(lambda: observation(1), other_act, [{"action": "key", "key": "TAB"}],
                           should_cancel=other.is_set)
        self.assertEqual(got["status"], "completed")
        other_act.assert_called_once()

    def test_cancellation_callback_errors_fail_closed_without_retry(self):
        for failure in (RuntimeError("cancel signal unavailable"), None, 0, 1, "yes"):
            for check_index in (0, 1, 2):
                with self.subTest(failure=failure, check_index=check_index):
                    checks = [False] * check_index + [failure]
                    should_cancel = Mock(side_effect=checks)
                    observe = Mock(return_value=observation(1))
                    act = Mock(return_value=result(2))
                    got = wb.run_batch(observe, act, [{"action": "key", "key": "TAB"}] * 2,
                                       should_cancel=should_cancel)
                    self.assertEqual(got["status"], "error")
                    self.assertIn("cancellation check", got["error"].lower())
                    self.assertEqual(got["failed_step"], None if check_index == 0 else check_index - 1)
                    self.assertEqual(got["completed"], max(0, check_index - 1))
                    self.assertEqual(should_cancel.call_count, check_index + 1)
                    self.assertEqual(observe.call_count, int(check_index > 0))
                    self.assertEqual(act.call_count, max(0, check_index - 1))

    def test_cancellation_validation_and_false_checks(self):
        steps = [{"action": "key", "key": "TAB"}] * 2
        observe, act = Mock(return_value=observation(1)), Mock(side_effect=[result(2), result(3)])
        check = Mock(return_value=False)
        got = wb.run_batch(observe, act, steps, should_cancel=check)
        self.assertEqual(got["status"], "completed")
        self.assertEqual(check.call_count, 3)
        self.assertEqual(act.call_count, 2)
        for kwargs in (call.kwargs for call in act.call_args_list):
            self.assertNotIn("should_cancel", kwargs)

        for invalid in (True, False, 1, "cancel"):
            observe, act = Mock(), Mock()
            with self.subTest(invalid=invalid), self.assertRaises(TypeError):
                wb.run_batch(observe, act, steps, should_cancel=invalid)
            observe.assert_not_called()
            act.assert_not_called()
        observe, act, check = Mock(), Mock(), Mock(return_value=True)
        with self.assertRaises(ValueError):
            wb.run_batch(observe, act, [{"action": "key", "key": "TAB"},
                                        {"action": "key", "key": "{DELETE}"}],
                         should_cancel=check)
        observe.assert_not_called()
        act.assert_not_called()
        check.assert_not_called()

    def test_resolves_each_element_from_action_response(self):
        observe = Mock(return_value=observation(1, [element(1)]))
        act = Mock(side_effect=[result(2, [element(2)]), result(3)])
        steps = [{"action": "invoke", "selector": {"name": "Save", "role": "Button"}},
                 {"action": "set_value", "selector": {"name": "Save"}, "text": "hello"}]
        original = copy.deepcopy(steps)
        got = wb.run_batch(observe, act, steps)
        self.assertEqual(got["status"], "completed")
        self.assertEqual(got["completed"], 2)
        self.assertEqual(act.call_args_list[0].kwargs, {"action": "invoke", "snapshot_id": 1, "element_id": "opaque-1"})
        self.assertEqual(act.call_args_list[1].kwargs, {"action": "set_value", "snapshot_id": 2, "element_id": "opaque-2", "text": "hello"})
        self.assertEqual(steps, original)
        observe.assert_called_once()

    def test_stale_error_returns_latest_and_never_retries(self):
        observe = Mock(return_value=observation(1, [element(1)]))
        act = Mock(return_value=result(3, [element(3)], "error", error="Stale snapshot"))
        steps = [{"action": "invoke", "selector": {"name": "Save"}}] * 2
        got = wb.run_batch(observe, act, steps)
        self.assertEqual(got["status"], "error")
        self.assertEqual(got["observation"]["snapshot_id"], 3)
        self.assertEqual(got["completed"], 0)
        self.assertEqual(got["failed_step"], 0)
        self.assertIn("Stale", got["error"])
        act.assert_called_once()

    def test_stop_on_failure_after_prior_success(self):
        act = Mock(side_effect=[result(2), result(3, status="error", error="partial")])
        got = wb.run_batch(lambda: observation(1), act,
                           [{"action": "key", "key": "TAB"}] * 3)
        self.assertEqual((got["status"], got["completed"], got["failed_step"]), ("error", 1, 1))
        self.assertEqual(len(got["results"]), 2)
        self.assertEqual(act.call_count, 2)

    def test_selector_failures_never_act(self):
        cases = [[], [element(1), element(2)], [element(1, actionable=False)],
                 [{"name": "Save", "actionable": True}], [element(1)]]
        for i, elements in enumerate(cases):
            state = observation(1, elements)
            if i == 4:
                state["accessibility"]["truncated"] = True
            act = Mock()
            with self.subTest(i=i):
                got = wb.run_batch(lambda: state, act, [{"action": "invoke", "selector": {"name": "Save"}}])
                self.assertEqual(got["status"], "error")
                act.assert_not_called()

    def test_selector_rechecked_for_second_step(self):
        act = Mock(return_value=result(2, [element(2), element(3)]))
        got = wb.run_batch(lambda: observation(1, [element(1)]), act,
                           [{"action": "invoke", "selector": {"name": "Save"}}] * 2)
        self.assertEqual((got["completed"], got["failed_step"]), (1, 1))
        self.assertIn("ambiguous", got["error"])
        act.assert_called_once()

    def test_action_exception_and_malformed_responses_stop(self):
        for response in (RuntimeError("unknown outcome"), None,
                         {"observation": observation(2)},
                         {"action_result": {"status": "input_sent"}},
                         result(1)):
            with self.subTest(response=response):
                act = Mock(side_effect=[response])
                got = wb.run_batch(lambda: observation(1), act, [{"action": "key", "key": "TAB"}] * 2)
                self.assertEqual(got["status"], "error")
                act.assert_called_once()

    def test_validation_is_before_any_callback(self):
        good = {"action": "key", "key": "TAB"}
        bad_lists = [[], [good] * 11, [good, {"action": "invoke", "element_id": "old"}],
                     [good, {"action": "click", "x": 2}],
                     [good, {"action": "scroll", "x": 1, "y": 2, "scroll": 0}],
                     [good, {"action": "invoke", "selector": {"id": "old"}}],
                     [good, {"action": "type", "text": None}],
                     [good, {"action": "key", "key": "TAB", "snapshot_id": 1}],
                     [good, {"action": "click", "x": True, "y": 0}]]
        for steps in bad_lists:
            observe, act = Mock(), Mock()
            with self.subTest(steps=steps), self.assertRaises(ValueError):
                wb.run_batch(observe, act, steps)
            observe.assert_not_called()
            act.assert_not_called()

    def test_explicit_coordinate_actions(self):
        act = Mock(return_value=result(2))
        got = wb.run_batch(lambda: observation(1), act,
                           [{"action": "scroll", "x": -10, "y": 20, "coordinate_space": "screen", "scroll": -2}])
        self.assertEqual(got["status"], "completed")
        act.assert_called_once_with(snapshot_id=1, action="scroll", x=-10, y=20, coordinate_space="screen", scroll=-2)

    def assert_preflight_rejected(self, step, *, exception=ValueError, **options):
        observe, act = Mock(), Mock()
        with self.assertRaises(exception):
            wb.run_batch(observe, act, [{"action": "invoke", "selector": {"name": "Save"}}, step], **options)
        observe.assert_not_called()
        act.assert_not_called()

    def test_pointer_actions_require_explicit_screen_coordinates(self):
        for action in ("click", "double_click", "right_click", "scroll"):
            for coordinate in (None, "image", "invalid"):
                step = {"action": action, "x": 1, "y": 2}
                if action == "scroll":
                    step["scroll"] = 1
                if coordinate is not None:
                    step["coordinate_space"] = coordinate
                with self.subTest(action=action, coordinate=coordinate):
                    self.assert_preflight_rejected(step)

            step = {"action": action, "x": 1, "y": 2, "coordinate_space": "screen"}
            if action == "scroll":
                step["scroll"] = 1
            act = Mock(return_value=result(2))
            self.assertEqual(wb.run_batch(lambda: observation(1), act, [step])["status"], "completed")
            act.assert_called_once_with(snapshot_id=1, **step)

    def test_text_preflight_rejects_over_limit_and_unpaired_surrogates(self):
        for action, limit in (("type", 4000), ("set_value", 10000)):
            for text in ("x" * (limit + 1), "\ud800", "text\udfff"):
                step = {"action": action, "text": text}
                if action == "set_value":
                    step["selector"] = {"name": "Save"}
                with self.subTest(action=action, length=len(text), text=repr(text[:10])):
                    self.assert_preflight_rejected(step)

            for text in ("", "x" * limit, "\U0001f600"):
                step = {"action": action, "text": text}
                if action == "set_value":
                    step["selector"] = {"name": "Save"}
                act = Mock(return_value=result(2))
                with self.subTest(action=action, length=len(text), valid=True):
                    got = wb.run_batch(lambda: observation(1, [element(1)]), act, [step])
                    self.assertEqual(got["status"], "completed")
                    act.assert_called_once()

    def test_key_grammar_preflight(self):
        # Empty plus fields are ignored; modifier aliases are normalized.
        valid = ["a", "0", "CTRL+A", " control + shift + escape ", "ALT+F12",
                 "TAB", "CTRL++A", "PGUP", "SPACE"]
        invalid = ["", "++", "CTRL+CTRL+A", "CTRL+CONTROL+A", "WIN+A", "CTRL+{DELETE}",
                   "CTRL+SHIFT", "F13", "F0", "PGDOWN", "é", "CTRL+A+B"]
        for key in valid:
            with self.subTest(key=key, valid=True):
                act = Mock(return_value=result(2))
                got = wb.run_batch(lambda: observation(1), act, [{"action": "key", "key": key}])
                self.assertEqual(got["status"], "completed")
                act.assert_called_once_with(snapshot_id=1, action="key", key=key)
        for key in invalid:
            with self.subTest(key=key, valid=False):
                self.assert_preflight_rejected({"action": "key", "key": key})

    def test_background_only_preflights_each_disallowed_action(self):
        actions = ("click", "double_click", "right_click", "scroll", "type", "key",
                   "set_focus", "minimize", "restore", "maximize", "close")
        for action in actions:
            step = {"action": action}
            if action in ("click", "double_click", "right_click", "scroll"):
                step.update(x=1, y=2, coordinate_space="screen")
                if action == "scroll":
                    step["scroll"] = 1
            elif action == "type":
                step["text"] = "hello"
            elif action == "key":
                step["key"] = "TAB"
            else:
                step["selector"] = {"name": "Save"}
            with self.subTest(action=action):
                self.assert_preflight_rejected(step, background_only=True)

    def test_background_only_allows_uia_actions_and_is_not_forwarded(self):
        for action in ("invoke", "set_value", "toggle", "select", "expand", "collapse",
                       "scroll_into_view", "set_range_value"):
            step = {"action": action, "selector": {"name": "Save"}}
            if action == "set_value":
                step["text"] = "value"
            if action == "set_range_value":
                step["number"] = 2
            act = Mock(return_value=result(2))
            with self.subTest(action=action):
                got = wb.run_batch(lambda: observation(1, [element(1)]), act, [step],
                                   background_only=True)
                self.assertEqual(got["status"], "completed")
                self.assertNotIn("background_only", act.call_args.kwargs)
        observe, act = Mock(), Mock()
        with self.assertRaises(TypeError):
            wb.run_batch(observe, act, [{"action": "key", "key": "TAB"}], background_only=1)
        observe.assert_not_called()
        act.assert_not_called()

    def test_exact_batch_size_and_supported_container_types(self):
        for count in (1, 10):
            for container in (list, tuple):
                with self.subTest(count=count, container=container):
                    sequence = container([{"action": "key", "key": "TAB"}] * count)
                    observe = Mock(return_value=observation(1))
                    act = Mock(side_effect=[result(i + 2) for i in range(count)])
                    got = wb.run_batch(observe, act, sequence)
                    self.assertEqual((got["status"], got["completed"]), ("completed", count))
                    observe.assert_called_once()
                    self.assertEqual(act.call_count, count)
                    self.assertEqual([call.kwargs["snapshot_id"] for call in act.call_args_list],
                                     list(range(1, count + 1)))
        for steps in ([], (), [{"action": "key", "key": "TAB"}] * 11,
                      iter([{"action": "key", "key": "TAB"}]), None, {}):
            observe, act = Mock(), Mock()
            with self.subTest(steps=steps), self.assertRaises(ValueError):
                wb.run_batch(observe, act, steps)
            observe.assert_not_called()
            act.assert_not_called()

    def test_all_action_schemas_reject_extra_parameters(self):
        actions = (
            "click", "double_click", "right_click", "scroll", "type", "key",
            "invoke", "set_value", "toggle", "select", "expand", "collapse",
            "scroll_into_view", "set_focus", "set_range_value",
            "minimize", "restore", "maximize", "close",
        )
        for action in actions:
            with self.subTest(action=action):
                self.assert_preflight_rejected({"action": action, "unexpected": True})
        for step in (None, "click", {}, {"action": "unknown"}, {"action": 5},
                     {"action": "key", "key": "TAB", "element_id": "fabricated"}):
            with self.subTest(step=step):
                self.assert_preflight_rejected(step)

    def test_every_uia_action_requires_valid_selector_and_resolves_real_id(self):
        actions = (
            "invoke", "set_value", "toggle", "select", "expand", "collapse",
            "scroll_into_view", "set_focus", "set_range_value",
            "minimize", "restore", "maximize", "close",
        )
        for action in actions:
            base = {"action": action}
            if action == "set_value":
                base["text"] = "value"
            if action == "set_range_value":
                base["number"] = 0
            for selector in (None, {}, {"id": "forged"}, {"name": " "},
                             {"visible": 1}, {"process_id": False}):
                with self.subTest(action=action, selector=selector):
                    step = dict(base)
                    if selector is not None:
                        step["selector"] = selector
                    self.assert_preflight_rejected(step)
            step = {**base, "selector": {"name": "Save", "role": "Button"}}
            expected = {**base, "snapshot_id": 1, "element_id": "opaque-1"}
            act = Mock(return_value=result(2))
            with self.subTest(action=action, valid=True):
                got = wb.run_batch(lambda: observation(1, [element(1)]), act, [step])
                self.assertEqual(got["status"], "completed")
                act.assert_called_once_with(**expected)

    def test_pointer_integer_arguments_and_scroll_exact_limits(self):
        for action in ("click", "double_click", "right_click", "scroll"):
            for name in ("x", "y"):
                for value in (None, True, 1.0, "1"):
                    step = {"action": action, "x": 1, "y": 2, "coordinate_space": "screen"}
                    if action == "scroll":
                        step["scroll"] = 1
                    step[name] = value
                    with self.subTest(action=action, parameter=name, value=value):
                        self.assert_preflight_rejected(step)
        for amount in (-21, 0, 21, True, 1.0, None, "1"):
            with self.subTest(scroll=amount):
                self.assert_preflight_rejected(
                    {"action": "scroll", "x": 0, "y": 0,
                     "coordinate_space": "screen", "scroll": amount}
                )
        for amount in (-20, -1, 1, 20):
            step = {"action": "scroll", "x": 0, "y": 0,
                    "coordinate_space": "screen", "scroll": amount}
            act = Mock(return_value=result(2))
            with self.subTest(scroll=amount, valid=True):
                self.assertEqual(wb.run_batch(lambda: observation(1), act, [step])["status"], "completed")
                act.assert_called_once_with(snapshot_id=1, **step)

    def test_set_range_value_exact_limits_and_types(self):
        selector = {"name": "Save"}
        for number in (-1e308, 1e308, 0, -1, 1.25):
            step = {"action": "set_range_value", "selector": selector, "number": number}
            act = Mock(return_value=result(2))
            with self.subTest(number=number, valid=True):
                got = wb.run_batch(lambda: observation(1, [element(1)]), act, [step])
                self.assertEqual(got["status"], "completed")
                act.assert_called_once_with(action="set_range_value", element_id="opaque-1",
                                            snapshot_id=1, number=float(number))
        for number in (math.nextafter(-1e308, -math.inf), math.nextafter(1e308, math.inf),
                       math.inf, -math.inf, math.nan):
            with self.subTest(number=number):
                self.assert_preflight_rejected(
                    {"action": "set_range_value", "selector": selector, "number": number}
                )
        for number in (True, False, None, "1", [], {}):
            with self.subTest(number=number):
                self.assert_preflight_rejected(
                    {"action": "set_range_value", "selector": selector, "number": number},
                    exception=TypeError,
                )
        self.assert_preflight_rejected(
            {"action": "set_range_value", "selector": selector, "number": 10**400},
            exception=ValueError,
        )

    def test_text_and_key_wrong_types_are_preflight_errors(self):
        for action in ("type", "set_value"):
            for text in (None, 1, True, b"text", []):
                step = {"action": action, "text": text}
                if action == "set_value":
                    step["selector"] = {"name": "Save"}
                with self.subTest(action=action, text=text):
                    self.assert_preflight_rejected(step)
        for key in (None, 1, True, b"TAB"):
            with self.subTest(key=key):
                self.assert_preflight_rejected({"action": "key", "key": key})
        for name in (
            "ENTER", "TAB", "ESC", "ESCAPE", "SPACE", "BACKSPACE", "DELETE",
            "INSERT", "HOME", "END", "LEFT", "RIGHT", "UP", "DOWN", "PGUP",
            "PGDN", *(f"F{i}" for i in range(1, 13)),
        ):
            act = Mock(return_value=result(2))
            with self.subTest(key=name, valid=True):
                self.assertEqual(wb.run_batch(lambda: observation(1), act,
                                              [{"action": "key", "key": name}])["status"], "completed")
                act.assert_called_once()

    def test_batch_provider_errors_preserve_latest_and_do_not_act(self):
        for change in (
            {"accessibility": None}, {"accessibility_error": "provider failed"},
            {"accessibility": {"elements": [], "incomplete": True}},
            {"accessibility": {"elements": [element(1), element(2)]}},
            {"accessibility": {"elements": [element(1, actionable=False)]}},
            {"accessibility": {"elements": [{"name": "Save", "actionable": True, "id": ""}]}},
        ):
            state = observation(1)
            state.update(change)
            observe, act = Mock(return_value=state), Mock()
            with self.subTest(change=change):
                got = wb.run_batch(observe, act, [{"action": "invoke", "selector": {"name": "Save"}}])
                self.assertEqual((got["status"], got["completed"], got["failed_step"]), ("error", 0, 0))
                self.assertIs(got["observation"], state)
                observe.assert_called_once()
                act.assert_not_called()

    def test_observation_and_action_failures_return_error_without_retry(self):
        act = Mock()
        observe = Mock(side_effect=RuntimeError("observe failed"))
        got = wb.run_batch(observe, act, [{"action": "key", "key": "TAB"}])
        self.assertEqual((got["status"], got["completed"], got["failed_step"]), ("error", 0, None))
        self.assertIn("observe failed", got["error"])
        observe.assert_called_once()
        act.assert_not_called()
        for snapshot in (None, 0, -1, True, "1"):
            observe, act = Mock(return_value={"snapshot_id": snapshot}), Mock()
            with self.subTest(snapshot=snapshot):
                got = wb.run_batch(observe, act, [{"action": "key", "key": "TAB"}])
                self.assertEqual((got["status"], got["failed_step"]), ("error", None))
                observe.assert_called_once()
                act.assert_not_called()
        observe = Mock(return_value=observation(1))
        act = Mock(side_effect=RuntimeError("provider failed"))
        got = wb.run_batch(observe, act, [{"action": "key", "key": "TAB"}] * 2)
        self.assertEqual((got["status"], got["completed"], got["failed_step"]), ("error", 0, 0))
        self.assertIn("outcome may be unknown", got["error"])
        observe.assert_called_once()
        act.assert_called_once()

    def test_invalid_initial_observation_never_acts(self):
        act = Mock()
        got = wb.run_batch(lambda: {}, act, [{"action": "key", "key": "TAB"}])
        self.assertEqual(got["failed_step"], None)
        act.assert_not_called()


if __name__ == "__main__":
    unittest.main()

"""Mock-only tests for the bounded declarative form plan helper."""
import threading
import unittest
from unittest.mock import Mock

import form_plan as fp


def element(n, *, name="Field", role="Edit", actionable=True,
            is_password=False, toggle_state=None, **extra):
    value = {
        "id": f"opaque-{n}", "name": name, "role": role,
        "actionable": actionable, "is_password": is_password,
    }
    if role == "CheckBox" and "supported_patterns" not in extra:
        value["supported_patterns"] = {"toggle": True}
    if toggle_state is not None:
        value["toggle_state"] = toggle_state
    value.update(extra)
    return value


def observation(n, elements=(), **extra):
    return {
        "snapshot_id": n,
        "accessibility": {
            "elements": list(elements), "truncated": False, "incomplete": False,
        },
        **extra,
    }


def action_response(n, elements=(), *, status="input_sent", error=None):
    result = {"status": status}
    if error is not None:
        result["error"] = error
    return {"action_result": result, "observation": observation(n, elements)}


class FormPlanTests(unittest.TestCase):
    def test_text_and_checkbox_plan_uses_only_explicit_uia_actions(self):
        initial = observation(1, [
            element(1, name="Name", automation_id="name", is_password=False),
            element(2, name="Terms", role="CheckBox", automation_id="terms",
                    is_password=False, toggle_state="off"),
        ])
        after_text = observation(2, [
            element(3, name="Name", automation_id="name", is_password=False),
            element(4, name="Terms", role="CheckBox", automation_id="terms",
                    is_password=False, toggle_state="off"),
        ])
        after_checkbox = observation(3, [
            element(5, name="Name", automation_id="name", is_password=False),
            element(6, name="Terms", role="CheckBox", automation_id="terms",
                    is_password=False, toggle_state="on"),
        ])
        observe = Mock(side_effect=[initial])
        act = Mock(side_effect=[
            {"action_result": {"status": "input_sent"}, "observation": after_text},
            {"action_result": {"status": "input_sent"}, "observation": after_checkbox},
        ])
        read_text = Mock(return_value={"ok": True, "text": "Ada", "truncated": False})
        got = fp.run_form_plan(
            observe, act,
            [
                {"kind": "text", "selector": {"automation_id": "name"},
                 "value": "Ada", "verify": True},
                {"kind": "checkbox", "selector": {"automation_id": "terms"},
                 "desired": True},
            ],
            read_text=read_text,
        )
        self.assertEqual(got["status"], "completed")
        self.assertEqual(got["completed"], 2)
        self.assertEqual(got["observation"]["snapshot_id"], 3)
        self.assertEqual([item["verification"] for item in got["results"]],
                         ["step_verified", "step_verified"])
        self.assertTrue(got["fully_verified"])
        self.assertEqual(
            [item["status"] for item in got["final_verification"]],
            ["verified", "verified"],
        )
        self.assertEqual(act.call_args_list[0].kwargs["action"], "set_value")
        self.assertEqual(act.call_args_list[0].kwargs["element_id"], "opaque-1")
        self.assertEqual(act.call_args_list[0].kwargs["text"], "Ada")
        self.assertEqual(act.call_args_list[1].kwargs["action"], "toggle")
        self.assertEqual(act.call_args_list[1].kwargs["element_id"], "opaque-4")
        self.assertNotIn("invoke", [call.kwargs["action"] for call in act.call_args_list])
        self.assertEqual(read_text.call_count, 2)
        self.assertEqual(read_text.call_args_list[0].kwargs, {
            "snapshot_id": 2, "element_id": "opaque-3",
            "selector": {"automation_id": "name"},
            "element": after_text["accessibility"]["elements"][0],
            "max_length": 1000,
        })
        self.assertEqual(read_text.call_args_list[1].kwargs, {
            "snapshot_id": 3, "element_id": "opaque-5",
            "selector": {"automation_id": "name"},
            "element": after_checkbox["accessibility"]["elements"][0],
            "max_length": 1000,
        })

    def test_reacquires_ids_after_each_mutation(self):
        first = observation(1, [element(1, name="A", automation_id="a")])
        second = observation(2, [element(2, name="A", automation_id="a"),
                                element(3, name="B", automation_id="b")])
        third = observation(3, [element(4, name="A", automation_id="a"),
                               element(5, name="B", automation_id="b")])
        act = Mock(side_effect=[
            {"action_result": {"status": "input_sent"}, "observation": second},
            {"action_result": {"status": "input_sent"}, "observation": third},
        ])
        got = fp.run_form_plan(
            lambda: first, act,
            [{"kind": "text", "selector": {"automation_id": "a"}, "value": "x"},
             {"kind": "text", "selector": {"automation_id": "b"}, "value": "y"}],
        )
        self.assertEqual(got["status"], "completed")
        self.assertEqual([call.kwargs["element_id"] for call in act.call_args_list],
                         ["opaque-1", "opaque-3"])
        self.assertEqual([call.kwargs["snapshot_id"] for call in act.call_args_list], [1, 2])

    def test_checkbox_on_off_strings_and_noop_are_safe(self):
        initial = observation(1, [element(1, role="CheckBox", toggle_state="on")])
        refreshed = observation(2, [element(2, role="CheckBox", toggle_state="on")])
        observe = Mock(side_effect=[initial, refreshed])
        act = Mock()
        got = fp.run_form_plan(
            observe, act,
            [{"kind": "checkbox", "selector": {"role": "CheckBox"}, "desired": True}],
        )
        self.assertEqual(got["status"], "completed")
        self.assertFalse(got["results"][0]["changed"])
        self.assertEqual(got["results"][0]["action"], "none")
        act.assert_not_called()
        self.assertEqual(observe.call_count, 2)

    def test_checkbox_callback_can_supply_state_and_postcondition_is_checked(self):
        initial = observation(1, [element(1, role="CheckBox")])
        after = observation(2, [element(2, role="CheckBox")])
        states = iter(["off", "on", "on"])
        read_toggle_state = Mock(side_effect=lambda **_: next(states))
        act = Mock(return_value=action_response(2, [element(2, role="CheckBox")]))
        got = fp.run_form_plan(
            lambda: initial, act,
            [{"kind": "checkbox", "selector": {"role": "CheckBox"}, "desired": True}],
            read_toggle_state=read_toggle_state,
        )
        self.assertEqual(got["status"], "completed")
        self.assertEqual(read_toggle_state.call_count, 3)
        self.assertEqual(act.call_args.kwargs["action"], "toggle")
        self.assertEqual(act.call_args.kwargs["element_id"], "opaque-1")

    def test_unknown_or_indeterminate_checkbox_state_fails_closed_without_act(self):
        for state in (None, "indeterminate", "unknown", "unexpected"):
            with self.subTest(state=state):
                state_element = element(1, role="CheckBox")
                if state is not None:
                    state_element["toggle_state"] = state
                act = Mock()
                got = fp.run_form_plan(
                    lambda state_element=state_element: observation(1, [state_element]),
                    act,
                    [{"kind": "checkbox", "selector": {"role": "CheckBox"}, "desired": True}],
                )
                self.assertEqual(got["status"], "error")
                self.assertEqual(got["failed_step"], 0)
                act.assert_not_called()

    def test_post_toggle_unknown_state_stops_without_retry(self):
        before = observation(1, [element(1, role="CheckBox", toggle_state="off")])
        after = observation(2, [element(2, role="CheckBox", toggle_state="indeterminate")])
        act = Mock(return_value=action_response(2, after["accessibility"]["elements"]))
        got = fp.run_form_plan(
            lambda: before, act,
            [{"kind": "checkbox", "selector": {"role": "CheckBox"}, "desired": True}],
        )
        self.assertEqual(got["status"], "error")
        self.assertEqual(got["failed_step"], 0)
        self.assertEqual(act.call_count, 1)
        self.assertIn("postcondition", got["error"])

    def test_ambiguous_incomplete_and_unactionable_elements_are_rejected(self):
        cases = [
            observation(1, [element(1), element(2)]),
            observation(1, [element(1)],),
            observation(1, [element(1, actionable=False)]),
        ]
        cases[1]["accessibility"]["incomplete"] = True
        for state in cases:
            with self.subTest(state=state):
                act = Mock()
                got = fp.run_form_plan(
                    lambda state=state: state, act,
                    [{"kind": "text", "selector": {"role": "Edit"}, "value": "x"}],
                )
                self.assertEqual(got["status"], "error")
                act.assert_not_called()

    def test_text_verification_protects_password_unknown_and_truncation(self):
        for is_password in (True, None):
            with self.subTest(is_password=is_password):
                item = element(1, is_password=is_password) if is_password is not None else element(1)
                after = element(2, is_password=is_password) if is_password is not None else element(2)
                if is_password is None:
                    item.pop("is_password")
                    after.pop("is_password")
                act = Mock(return_value=action_response(2, [after]))
                read_text = Mock(return_value={"ok": True, "text": "secret", "truncated": False})
                got = fp.run_form_plan(
                    lambda item=item: observation(1, [item]), act,
                    [{"kind": "text", "selector": {"role": "Edit"},
                      "value": "secret", "verify": True}],
                    read_text=read_text,
                )
                self.assertEqual(got["status"], "error")
                self.assertEqual(act.call_count, 0)
                read_text.assert_not_called()

        before = observation(1, [element(1, is_password=False)])
        after = observation(2, [element(2, is_password=False)])
        act = Mock(return_value=action_response(2, after["accessibility"]["elements"]))
        read_text = Mock(return_value={"ok": True, "text": "x", "truncated": True})
        got = fp.run_form_plan(
            lambda: before, act,
            [{"kind": "text", "selector": {"role": "Edit"},
              "value": "x", "verify": True}],
            read_text=read_text,
        )
        self.assertEqual(got["status"], "error")
        self.assertEqual(act.call_count, 1)
        self.assertIn("truncated", got["error"])

    def test_text_without_verification_never_reads(self):
        before = observation(1, [element(1, is_password=True)])
        after = observation(2, [element(2, is_password=True)])
        act = Mock(return_value=action_response(2, after["accessibility"]["elements"]))
        read_text = Mock()
        got = fp.run_form_plan(
            lambda: before, act,
            [{"kind": "text", "selector": {"role": "Edit"}, "value": "secret"}],
            read_text=read_text,
        )
        self.assertEqual(got["status"], "completed")
        read_text.assert_not_called()

    def test_action_failure_unknown_outcome_is_not_retried(self):
        before = observation(1, [element(1)])
        act = Mock(side_effect=RuntimeError("stale or blocked"))
        got = fp.run_form_plan(
            lambda: before, act,
            [{"kind": "text", "selector": {"role": "Edit"}, "value": "x"},
             {"kind": "text", "selector": {"role": "Edit"}, "value": "y"}],
        )
        self.assertEqual(got["status"], "error")
        self.assertEqual(got["failed_step"], 0)
        self.assertEqual(act.call_count, 1)
        self.assertEqual(got["completed"], 0)

    def test_stale_action_response_is_delegated_and_not_retried(self):
        before = observation(1, [element(1)])
        stale = {"action_result": {"status": "input_sent"}, "observation": observation(1)}
        act = Mock(return_value=stale)
        got = fp.run_form_plan(
            lambda: before, act,
            [{"kind": "text", "selector": {"role": "Edit"}, "value": "x"}],
        )
        self.assertEqual(got["status"], "error")
        self.assertEqual(act.call_count, 1)
        self.assertIn("stale", got["error"].lower())

    def test_validation_happens_before_observe_or_act(self):
        observe, act = Mock(), Mock()
        invalid_plans = [
            [], [{"kind": "text", "selector": {"role": "Edit"}}],
            [{"kind": "button", "selector": {"role": "Button"}, "value": "x"}],
            [{"kind": "text", "selector": {"id": "forged"}, "value": "x"}],
            [{"kind": "checkbox", "selector": {"role": "CheckBox"}, "desired": 1}],
            [{"kind": "text", "selector": {"role": "Edit"}, "value": "x", "verify": True}],
        ]
        for steps in invalid_plans:
            with self.subTest(steps=steps):
                with self.assertRaises((ValueError, TypeError)):
                    fp.run_form_plan(observe, act, steps)
        observe.assert_not_called()
        act.assert_not_called()

        with self.assertRaises(ValueError):
            fp.run_form_plan(observe, act,
                             [{"kind": "text", "selector": {"role": "Edit"},
                               "value": "x"}] * 11)
        observe.assert_not_called()
        act.assert_not_called()

    def test_no_submit_invoke_or_arbitrary_step_kind_can_be_smuggled_in(self):
        observe, act = Mock(), Mock()
        for kind in ("invoke", "submit", "button", "key", "click"):
            with self.subTest(kind=kind):
                with self.assertRaises(ValueError):
                    fp.run_form_plan(observe, act, [{"kind": kind}])
        observe.assert_not_called()
        act.assert_not_called()

    def test_callback_cancellation_is_cooperative_and_request_local(self):
        before = observation(1, [element(1)])
        act = Mock()
        cancel = Mock(return_value=True)
        got = fp.run_form_plan(
            lambda: before, act,
            [{"kind": "text", "selector": {"role": "Edit"}, "value": "x"}],
            should_cancel=cancel,
        )
        self.assertEqual(got["status"], "error")
        self.assertIsNone(got["observation"])
        act.assert_not_called()

        cancel = threading.Event()
        act = Mock(return_value=action_response(2, [element(2)]))
        completed = fp.run_form_plan(
            lambda: before, act,
            [{"kind": "text", "selector": {"role": "Edit"}, "value": "x"}],
            should_cancel=cancel.is_set,
        )
        self.assertEqual(completed["status"], "completed")

    def test_noop_reacquire_rejects_stale_observation(self):
        first = observation(2, [element(1, role="CheckBox", toggle_state="on")])
        stale = observation(2, [element(2, role="CheckBox", toggle_state="on")])
        act = Mock()
        got = fp.run_form_plan(
            Mock(side_effect=[first, stale]), act,
            [{"kind": "checkbox", "selector": {"role": "CheckBox"}, "desired": True}],
        )
        self.assertEqual(got["status"], "error")
        act.assert_not_called()

    def test_final_observation_is_latest_and_results_do_not_echo_text(self):
        before = observation(1, [element(1)])
        after = observation(2, [element(2)])
        act = Mock(return_value=action_response(2, after["accessibility"]["elements"]))
        secret = "do-not-echo"
        got = fp.run_form_plan(
            lambda: before, act,
            [{"kind": "text", "selector": {"role": "Edit"}, "value": secret}],
        )
        self.assertEqual(got["observation"], after)
        self.assertNotIn(secret, repr(got["results"]))


if __name__ == "__main__":
    unittest.main()

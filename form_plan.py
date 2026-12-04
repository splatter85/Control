"""Bounded, declarative UIA form filling for the Windows Control parent.

This module is intentionally callback-only: importing it never initializes UIA,
connects to a desktop, starts an application, or imports the MCP server.  The
parent supplies an observation callback and the existing ``wait_batch``-style
``act`` callback.  The helper accepts only explicit text-field and checkbox
steps; it never infers fields, invokes buttons, submits forms, sends keys, or
uses arbitrary predicates supplied by a caller.

Public entry point
------------------
``run_form_plan(observe, act, steps, *, read_text=None,
read_toggle_state=None, background_only=True, should_cancel=None)``

``steps`` is a list/tuple of at most ten dictionaries.  A text step is::

    {"kind": "text", "selector": {"automation_id": "name"},
     "value": "Ada", "verify": True, "max_read_length": 1000}

``verify`` and ``max_read_length`` are optional; verification is never implicit.
A checkbox step is::

    {"kind": "checkbox", "selector": {"automation_id": "terms"},
     "desired": True}

Selectors use the same exact, accessibility-only fields as ``wait_batch`` and
must resolve to exactly one actionable element in a complete observation.  No
IDs are accepted in a plan.  The helper resolves the selector against the
latest observation immediately before each mutation and delegates stale
snapshot enforcement to the parent's ``act`` callback through
``wait_batch.run_batch``.  A mutation is never retried.

Callbacks
---------
``observe() -> Mapping`` must return the parent's normalized observation with a
positive integer ``snapshot_id`` and nested accessibility data compatible with
``wait_batch.run_batch``.  Each successful action must return the existing
``wait_batch`` response shape: ``{"action_result": {"status":
"input_sent", ...}, "observation": fresh_observation}``.

``read_toggle_state`` is optional.  If an element record has a ``toggle_state``
field, the UIA strings ``"on"`` and ``"off"`` are used as True/False;
``"indeterminate"``, ``"unknown"``, ``None`` and any other value are unknown.
A boolean is also accepted for simple parent adapters.  Otherwise, when supplied, the
callback is called as::

    read_toggle_state(*, snapshot_id, element_id, selector, element)

It must return ``"on"``/``"off"`` (or a boolean for a simple adapter), or
``{"ok": True, "state": "on"|"off"}``.  Any other result is unknown and fails
closed.  This callback must only read the live UIA toggle state; the parent
owns its stale-ID and thread checks.

``read_text`` is optional and is used only for a step with ``verify=True``.  It
is called as::

    read_text(*, snapshot_id, element_id, selector, element, max_length)

It may return a string (treated as not truncated) or the existing bounded
``read_text`` shape ``{"ok": True, "text": str, "truncated": bool}``.
Password/unknown-password elements (``is_password`` not exactly ``False``) are
never read.  A bounded final verification pass also runs after all steps for
every requested text verification, using the final intended value for repeated
selectors.  Truncated or malformed text reads fail closed.

The returned dictionary is concise and JSON-compatible.  ``results`` contains
one redacted outcome per attempted/no-op step; text values are never echoed.
Step checks are reported as ``step_verified``.  Final checks are separate in
``final_verification`` and a successful plan reports ``fully_verified=True``
only when every final requirement passes.  A repeated selector is checked
against its last intended value; a mismatch never reapplies an action.
Operational failures are returned with ``status="error"`` and a
zero-based ``failed_step``.  Invalid plan/API arguments raise before any
callback runs.  Cancellation is cooperative and checked before observation,
before each step, and by the delegated single-action batch.  It cannot undo an
in-flight action.

Checkbox steps require the resolved element to have role exactly ``"CheckBox"``
and ``supported_patterns["toggle"] is True``.  Missing or false pattern
metadata fails closed before mutation.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from typing import Any

import wait_batch

MAX_FORM_STEPS = 10
MAX_TEXT_LENGTH = 10_000
DEFAULT_READ_LENGTH = 1_000
_SELECTOR_FIELDS = {
    "name", "role", "automation_id", "class_name", "process_id", "handle",
    "enabled", "visible", "is_password",
}
_TEXT_FIELDS = {"kind", "selector", "value", "verify", "max_read_length"}
_CHECKBOX_FIELDS = {"kind", "selector", "desired"}


def _positive_snapshot(observation: Any) -> int:
    if not isinstance(observation, Mapping):
        raise ValueError("observation must be a mapping")
    value = observation.get("snapshot_id")
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError("observation requires a positive integer snapshot_id")
    return value


def _selector(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not value:
        raise ValueError("selector must be a nonempty mapping")
    result = dict(value)
    if any(not isinstance(key, str) or key not in _SELECTOR_FIELDS for key in result):
        raise ValueError("selector contains unsupported fields")
    for key, item in result.items():
        if key in {"enabled", "visible", "is_password"}:
            valid = type(item) is bool
        elif key in {"handle", "process_id"}:
            valid = isinstance(item, int) and not isinstance(item, bool) and item > 0
        else:
            valid = isinstance(item, str) and bool(item.strip())
        if not valid:
            raise ValueError(f"invalid selector value for {key}")
    return result


def _utf16_text(value: Any, *, name: str, limit: int) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    if len(value) > limit:
        raise ValueError(f"{name} is limited to {limit} characters")
    try:
        value.encode("utf-16-le", errors="strict")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{name} must be valid UTF-16") from exc
    return value


def _read_length(value: Any) -> int:
    if value is None:
        return DEFAULT_READ_LENGTH
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("max_read_length must be an integer")
    if not 1 <= value <= MAX_TEXT_LENGTH:
        raise ValueError(f"max_read_length must be between 1 and {MAX_TEXT_LENGTH}")
    return value


def _selector_key(selector: Mapping[str, Any]) -> tuple[tuple[str, Any], ...]:
    return tuple(sorted(selector.items()))


def _validate_steps(steps: Any) -> list[dict[str, Any]]:
    if not isinstance(steps, (list, tuple)) or not 1 <= len(steps) <= MAX_FORM_STEPS:
        raise ValueError(f"steps must contain 1..{MAX_FORM_STEPS} actions")
    result: list[dict[str, Any]] = []
    for step in steps:
        if not isinstance(step, Mapping):
            raise ValueError("each form step must be a mapping")
        kind = step.get("kind")
        if kind == "text":
            if set(step) - _TEXT_FIELDS:
                raise ValueError("unsupported parameters for text step")
            item = {
                "kind": kind,
                "selector": _selector(step.get("selector")),
                "value": _utf16_text(step.get("value"), name="value", limit=MAX_TEXT_LENGTH),
                "verify": step.get("verify", False),
                "max_read_length": _read_length(step.get("max_read_length")),
            }
            if type(item["verify"]) is not bool:
                raise TypeError("verify must be a bool")
            if item["verify"] and item["selector"].get("is_password") is True:
                raise ValueError("password selectors cannot request text verification")
            if item["verify"] and len(item["value"]) > item["max_read_length"]:
                raise ValueError(
                    "verify=True requires value length to fit within max_read_length"
                )
        elif kind == "checkbox":
            if set(step) - _CHECKBOX_FIELDS:
                raise ValueError("unsupported parameters for checkbox step")
            desired = step.get("desired")
            if type(desired) is not bool:
                raise TypeError("desired must be a bool")
            item = {
                "kind": kind,
                "selector": _selector(step.get("selector")),
                "desired": desired,
            }
        else:
            raise ValueError("kind must be 'text' or 'checkbox'")
        result.append(item)
    return result


def _final_requirements(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse repeated targets to their final intended state.

    A text target becomes a final verification requirement once any step asks
    for verification. Later text steps update the expected value even when
    their own step verification is disabled, so an earlier step cannot make a
    later change appear fully verified.
    """
    requirements: dict[tuple[str, tuple[tuple[str, Any], ...]], dict[str, Any]] = {}
    for index, step in enumerate(steps):
        key = (step["kind"], _selector_key(step["selector"]))
        if step["kind"] == "text":
            existing = requirements.get(key)
            if existing is None and not step["verify"]:
                continue
            if existing is None:
                existing = {
                    "kind": "text",
                    "selector": dict(step["selector"]),
                    "expected": step["value"],
                    "max_read_length": step["max_read_length"],
                    "requested_steps": [index],
                    "last_step": index,
                }
                requirements[key] = existing
            else:
                existing["expected"] = step["value"]
                existing["max_read_length"] = step["max_read_length"]
                existing["last_step"] = index
                if step["verify"]:
                    existing["requested_steps"].append(index)
        else:
            existing = requirements.get(key)
            if existing is None:
                existing = {
                    "kind": "checkbox",
                    "selector": dict(step["selector"]),
                    "desired": step["desired"],
                    "requested_steps": [index],
                    "last_step": index,
                }
                requirements[key] = existing
            else:
                existing["desired"] = step["desired"]
                existing["last_step"] = index
                existing["requested_steps"].append(index)

    for requirement in requirements.values():
        if (
            requirement["kind"] == "text"
            and len(requirement["expected"]) > requirement["max_read_length"]
        ):
            raise ValueError(
                "final text verification value length exceeds max_read_length"
            )
    return list(requirements.values())


def _accessibility_records(observation: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    if observation.get("accessibility_error"):
        raise ValueError("accessibility observation failed")
    accessibility = observation.get("accessibility")
    if not isinstance(accessibility, Mapping):
        raise ValueError("accessibility observation unavailable")
    if accessibility.get("truncated") or accessibility.get("incomplete"):
        raise ValueError("accessibility observation is truncated or incomplete")
    records = accessibility.get("elements")
    if not isinstance(records, list) or any(not isinstance(item, Mapping) for item in records):
        raise ValueError("invalid accessibility element records")
    return records


def _resolve(observation: Mapping[str, Any], selector: Mapping[str, Any]) -> dict[str, Any]:
    records = _accessibility_records(observation)
    matches = [
        item for item in records
        if all(
            key in item and type(item[key]) is type(value) and item[key] == value
            for key, value in selector.items()
        )
    ]
    if len(matches) > 1:
        raise ValueError("element selector is ambiguous")
    if not matches:
        raise ValueError("element selector did not match")
    record = dict(matches[0])
    if record.get("actionable") is not True:
        raise ValueError("matched element is not actionable")
    element_id = record.get("id")
    if not isinstance(element_id, str) or not element_id:
        raise ValueError("matched element has no usable ID")
    return record


def _require_checkbox_target(element: Mapping[str, Any]) -> None:
    if element.get("role") != "CheckBox":
        raise ValueError("checkbox target role must be exactly CheckBox")
    patterns = element.get("supported_patterns")
    if not isinstance(patterns, Mapping) or patterns.get("toggle") is not True:
        raise ValueError("checkbox target does not expose a confirmed toggle pattern")


def _cancel_check(should_cancel: Callable[[], bool] | None) -> None:
    if should_cancel is None:
        return
    try:
        value = should_cancel()
    except Exception as exc:
        raise RuntimeError(
            f"cancellation check failed: {type(exc).__name__}"
        ) from exc
    if type(value) is not bool:
        raise ValueError("cancellation check must return a bool")
    if value:
        raise RuntimeError("form plan cancelled")


def _callback_context(
    *, observation: Mapping[str, Any], selector: Mapping[str, Any], element: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        "snapshot_id": _positive_snapshot(observation),
        "element_id": element["id"],
        "selector": dict(selector),
        "element": copy.deepcopy(dict(element)),
    }


def _toggle_state(
    observation: Mapping[str, Any], selector: Mapping[str, Any], element: Mapping[str, Any],
    reader: Callable[..., Any] | None,
) -> tuple[bool | None, str | None]:
    state = element.get("toggle_state")
    if state in ("on", "off"):
        return state == "on", None
    if type(state) is bool:
        return state, None
    if reader is None:
        return None, "toggle state is unknown"
    context = _callback_context(observation=observation, selector=selector, element=element)
    try:
        value = reader(**context)
    except Exception as exc:
        return None, f"toggle state callback failed: {type(exc).__name__}"
    if value in ("on", "off"):
        return value == "on", None
    if type(value) is bool:
        return value, None
    if isinstance(value, Mapping) and value.get("ok") is True:
        state = value.get("state")
        if state in ("on", "off"):
            return state == "on", None
        if type(state) is bool:
            return state, None
    return None, "toggle state callback returned an unknown state"


def _text_read(
    observation: Mapping[str, Any], selector: Mapping[str, Any], element: Mapping[str, Any],
    reader: Callable[..., Any], max_length: int,
) -> tuple[str | None, bool | None, str | None]:
    # Unknown/password is deliberately protected even if a parent callback is supplied.
    if element.get("is_password") is not False:
        return None, None, "text verification is refused for password or unknown-password elements"
    context = _callback_context(observation=observation, selector=selector, element=element)
    context["max_length"] = max_length
    try:
        value = reader(**context)
    except Exception as exc:
        return None, None, f"text verification callback failed: {type(exc).__name__}"
    if isinstance(value, str):
        if len(value) > max_length:
            return None, None, "text verification callback exceeded its bound"
        return value, False, None
    if not isinstance(value, Mapping) or value.get("ok") is not True:
        return None, None, "text verification returned an unknown result"
    text = value.get("text")
    truncated = value.get("truncated")
    if not isinstance(text, str) or type(truncated) is not bool or len(text) > max_length:
        return None, None, "text verification returned a malformed result"
    return text, truncated, None


def _final_verify(
    observation: Mapping[str, Any],
    requirements: list[dict[str, Any]],
    *,
    read_text: Callable[..., Any] | None,
    read_toggle_state: Callable[..., Any] | None,
) -> tuple[bool, list[dict[str, Any]], str | None]:
    """Verify final intent without sending any mutation."""
    final_results: list[dict[str, Any]] = []
    for requirement in requirements:
        selector = requirement["selector"]
        base = {
            "kind": requirement["kind"],
            "last_step": requirement["last_step"],
            "requested_steps": list(requirement["requested_steps"]),
        }
        try:
            element = _resolve(observation, selector)
            if requirement["kind"] == "checkbox":
                _require_checkbox_target(element)
                state, state_error = _toggle_state(
                    observation, selector, element, read_toggle_state
                )
                if state_error:
                    raise ValueError(state_error)
                expected = requirement["desired"]
                if state != expected:
                    base.update({
                        "status": "error",
                        "desired": expected,
                        "observed_state": "on" if state is True else "off" if state is False else "unknown",
                        "error": "final checkbox state mismatch",
                    })
                    final_results.append(base)
                    return False, final_results, "final checkbox state mismatch"
                base.update({
                    "status": "verified",
                    "desired": expected,
                    "observed_state": "on" if state else "off",
                })
                final_results.append(base)
                continue

            if read_text is None:
                raise ValueError("read_text is required for final text verification")
            text, truncated, read_error = _text_read(
                observation,
                selector,
                element,
                read_text,
                requirement["max_read_length"],
            )
            if read_error:
                raise ValueError(read_error)
            if truncated:
                raise ValueError("final text verification is truncated")
            expected = requirement["expected"]
            if text != expected:
                base.update({
                    "status": "error",
                    "expected_length": len(expected),
                    "observed_length": len(text or ""),
                    "error": "final text verification mismatch",
                })
                final_results.append(base)
                return False, final_results, "final text verification mismatch"
            base.update({
                "status": "verified",
                "expected_length": len(expected),
            })
            final_results.append(base)
        except Exception as exc:
            base.update({"status": "error", "error": str(exc)})
            final_results.append(base)
            return False, final_results, str(exc)
    return True, final_results, None


def _fresh_observation(
    observe: Callable[[], Mapping[str, Any]], previous: Mapping[str, Any]
) -> Mapping[str, Any]:
    previous_id = _positive_snapshot(previous)
    try:
        candidate = observe()
    except Exception as exc:
        raise RuntimeError(f"observation callback failed: {type(exc).__name__}") from exc
    candidate_id = _positive_snapshot(candidate)
    if candidate_id <= previous_id:
        raise ValueError("observation callback returned a stale snapshot")
    return candidate


def _error_result(
    *, results: list[dict[str, Any]], completed: int, failed_step: int | None,
    observation: Mapping[str, Any] | None, error: str,
) -> dict[str, Any]:
    return {
        "status": "error",
        "completed": completed,
        "results": results,
        "observation": observation,
        "failed_step": failed_step,
        "error": error,
    }


def _cancelled_result(
    *, results: list[dict[str, Any]], observation: Mapping[str, Any] | None,
    failed_step: int | None, error: str,
) -> dict[str, Any]:
    return _error_result(
        results=results, completed=sum(item.get("status") == "completed" for item in results),
        failed_step=failed_step, observation=observation, error=error,
    )


def run_form_plan(
    observe: Callable[[], Mapping[str, Any]],
    act: Callable[..., Mapping[str, Any]],
    steps: Any,
    *,
    read_text: Callable[..., Any] | None = None,
    read_toggle_state: Callable[..., Any] | None = None,
    background_only: bool = True,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Execute an explicit, bounded text/checkbox plan without submit actions.

    The function raises ``TypeError``/``ValueError`` for invalid API arguments
    and returns a result dictionary for observation, action, verification, and
    cancellation failures.  It performs at most one mutation per plan step.
    """
    if not callable(observe) or not callable(act):
        raise TypeError("observe and act must be callable")
    if read_text is not None and not callable(read_text):
        raise TypeError("read_text must be callable or None")
    if read_toggle_state is not None and not callable(read_toggle_state):
        raise TypeError("read_toggle_state must be callable or None")
    if type(background_only) is not bool:
        raise TypeError("background_only must be a bool")
    if should_cancel is not None and not callable(should_cancel):
        raise TypeError("should_cancel must be callable or None")

    validated = _validate_steps(steps)
    final_requirements = _final_requirements(validated)
    if any(step["verify"] for step in validated if step["kind"] == "text") and read_text is None:
        raise ValueError("read_text is required for verify=True text steps")

    results: list[dict[str, Any]] = []
    completed = 0
    observation: Mapping[str, Any] | None = None
    try:
        _cancel_check(should_cancel)
        try:
            observation = observe()
        except Exception as exc:
            raise RuntimeError(f"observation callback failed: {type(exc).__name__}") from exc
        _positive_snapshot(observation)
    except Exception as exc:
        return _cancelled_result(
            results=results, observation=observation, failed_step=None,
            error=f"{type(exc).__name__}: {exc}",
        )

    for index, step in enumerate(validated):
        action_name: str | None = None
        action_result: dict[str, Any] | None = None
        try:
            _cancel_check(should_cancel)
            selector = step["selector"]
            element = _resolve(observation, selector)

            if step["kind"] == "checkbox":
                _require_checkbox_target(element)
                state, state_error = _toggle_state(
                    observation, selector, element, read_toggle_state
                )
                if state_error:
                    raise ValueError(state_error)

                # If the first read says no mutation is needed, reacquire once so
                # the no-op decision is also scoped to a fresh observation.
                if state == step["desired"]:
                    _cancel_check(should_cancel)
                    observation = _fresh_observation(observe, observation)
                    element = _resolve(observation, selector)
                    state, state_error = _toggle_state(
                        observation, selector, element, read_toggle_state
                    )
                    if state_error:
                        raise ValueError(state_error)

                if state == step["desired"]:
                    results.append({
                        "index": index, "kind": "checkbox", "status": "completed",
                        "action": "none", "changed": False,
                        "desired": step["desired"], "verification": "step_verified",
                    })
                    completed += 1
                    continue

                action_name = "toggle"
                batch = wait_batch.run_batch(
                    lambda: observation, act,
                    [{"action": "toggle", "selector": dict(selector)}],
                    background_only=background_only,
                    should_cancel=should_cancel,
                )
                observation = batch.get("observation", observation)
                if batch.get("status") != "completed":
                    action_result = (batch.get("results") or [None])[-1]
                    raise RuntimeError(batch.get("error", "toggle action failed; outcome may be unknown"))
                action_result = batch["results"][0]
                try:
                    element = _resolve(observation, selector)
                    _require_checkbox_target(element)
                except Exception as exc:
                    raise RuntimeError(
                        "toggle action was sent; postcondition is unknown: " + str(exc)
                    ) from exc
                after, state_error = _toggle_state(
                    observation, selector, element, read_toggle_state
                )
                if state_error:
                    raise RuntimeError(
                        "toggle action was sent; postcondition is unknown: " + state_error
                    )
                if after != step["desired"]:
                    raise RuntimeError(
                        "toggle action was sent; desired toggle state was not verified"
                    )
                results.append({
                    "index": index, "kind": "checkbox", "status": "completed",
                    "action": action_name, "changed": True,
                    "desired": step["desired"], "verification": "step_verified",
                    "action_result": copy.deepcopy(action_result),
                })
                completed += 1
                continue

            # Text field.  Password and unknown-password fields may be filled
            # with the explicit caller value, but are never read by this helper.
            action_name = "set_value"
            if step["verify"] and element.get("is_password") is not False:
                raise ValueError(
                    "text verification is refused for password or unknown-password elements"
                )
            batch = wait_batch.run_batch(
                lambda: observation, act,
                [{"action": "set_value", "selector": dict(selector), "text": step["value"]}],
                background_only=background_only,
                should_cancel=should_cancel,
            )
            observation = batch.get("observation", observation)
            if batch.get("status") != "completed":
                action_result = (batch.get("results") or [None])[-1]
                raise RuntimeError(batch.get("error", "set_value failed; outcome may be unknown"))
            action_result = batch["results"][0]
            verification = "not_requested"
            if step["verify"]:
                try:
                    element = _resolve(observation, selector)
                except Exception as exc:
                    raise RuntimeError(
                        "set_value was sent; text postcondition is unknown: " + str(exc)
                    ) from exc
                text, truncated, read_error = _text_read(
                    observation, selector, element, read_text, step["max_read_length"]
                )
                if read_error:
                    raise RuntimeError(
                        "set_value was sent; text postcondition is unknown: " + read_error
                    )
                if truncated:
                    raise RuntimeError(
                        "set_value was sent; text postcondition is truncated"
                    )
                if text != step["value"]:
                    raise RuntimeError(
                        "set_value was sent; desired text was not verified"
                    )
                verification = "step_verified"
            results.append({
                "index": index, "kind": "text", "status": "completed",
                "action": action_name, "changed": True,
                "verification": verification,
                "action_result": copy.deepcopy(action_result),
            })
            completed += 1
        except Exception as exc:
            failed = {
                "index": index, "kind": step["kind"], "status": "error",
                "action": action_name or "none",
                "error": str(exc),
            }
            if action_result is not None:
                failed["action_result"] = copy.deepcopy(action_result)
            results.append(failed)
            return _error_result(
                results=results, completed=completed, failed_step=index,
                observation=observation, error=f"{type(exc).__name__}: {exc}",
            )

    if final_requirements:
        try:
            _cancel_check(should_cancel)
        except Exception as exc:
            return {
                "status": "error",
                "completed": completed,
                "results": results,
                "observation": observation,
                "failed_step": None,
                "failed_phase": "final_verification",
                "final_verification": [],
                "verification": {"status": "cancelled", "final": []},
                "fully_verified": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        passed, final_results, final_error = _final_verify(
            observation,
            final_requirements,
            read_text=read_text,
            read_toggle_state=read_toggle_state,
        )
        if not passed:
            return {
                "status": "error",
                "completed": completed,
                "results": results,
                "observation": observation,
                "failed_step": None,
                "failed_phase": "final_verification",
                "final_verification": final_results,
                "verification": {"status": "failed", "final": final_results},
                "fully_verified": False,
                "error": f"RuntimeError: {final_error or 'final verification failed'}",
            }
        return {
            "status": "completed",
            "completed": completed,
            "results": results,
            "observation": observation,
            "final_verification": final_results,
            "verification": {"status": "fully_verified", "final": final_results},
            "fully_verified": True,
        }

    return {
        "status": "completed", "completed": completed,
        "results": results, "observation": observation,
        "final_verification": [],
        "verification": {"status": "not_requested", "final": []},
        "fully_verified": False,
    }


# A descriptive alias for callers that prefer an execute-style name.
execute_form_plan = run_form_plan

__all__ = [
    "DEFAULT_READ_LENGTH", "MAX_FORM_STEPS", "MAX_TEXT_LENGTH",
    "execute_form_plan", "run_form_plan",
]

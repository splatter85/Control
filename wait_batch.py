"""Callback-only wait and action-batch helpers for Windows Control.

No desktop or server imports are made. All callbacks run synchronously on the
calling thread. The parent must serialize observe/act calls with other users of
its snapshot state and must retain its existing foreground, identity, permission,
and user-authorization checks. In particular, observation plus action is not
atomic. Callback/provider calls can block: timeout bounds polling and sleeping,
not the execution time of a callback, and cannot interrupt one.

API (all results are dictionaries):

* ``wait_for(observe, predicate, *, timeout=10, interval=.2)`` calls
  ``observe() -> observation`` and ``predicate(observation) -> bool``. It returns
  ``status`` ("matched", "timeout", or "error"), ``observation`` (last
  successful observation, or None), ``polls`` and, on timeout/error, ``error``.
  It observes once even for timeout=0; otherwise no new poll starts at or after
  the deadline. A result that finishes after the deadline is a timeout. Callback
  exceptions stop the wait and are reported; they are never retried.
* ``wait_for_window(observe, selector, **timing)`` waits for exactly one window
  matching an exact selector. ``wait_for_element`` does the same for an element
  in ``observation['accessibility']['elements']``. Missing matches continue
  polling; ambiguous, truncated, incomplete or failed observations stop with an
  error, since absence/uniqueness cannot be established reliably.
* ``wait_for_state(observe, predicate, **timing)`` is an alias of ``wait_for``.
  ``wait_for_change(observe, baseline, projection, **timing)`` compares
  ``projection(observation)`` with an explicit baseline *projected value* (not
  an observation). Choose a meaningful projection: snapshot/element IDs change
  on every observation even when the UI does not.
* ``run_batch(observe, act, steps, *, background_only=False, should_cancel=None)``
  accepts an explicit list/tuple of 1..10 action dictionaries.
  ``observe()`` returns a state dict with a ``snapshot_id``;
  ``act(**kwargs)`` receives that snapshot_id, action and action parameters and
  returns ``{'action_result': {'status': 'input_sent' | 'error', ...},
  'observation': state}``. Adapt the server's JSON/MCP response in the parent.
  For all UIA actions provide ``selector`` instead of an element ID;
  exact matching resolves it from the latest observation immediately before each
  action. Other supported actions and their parameters mirror server.act. An
  action response's observation is used for the next step. There is no retry,
  including after a stale-snapshot error. The first error, missing/malformed
  response, or exception stops the batch; an exception may mean input was sent.
  Returns ``status`` ("completed" or "error"), ``completed`` (count), ``results``
  (returned action_result dicts in order), ``observation`` (latest available),
  and on failure ``failed_step`` (zero-based, or None before the first step) and
  ``error``. "input_sent" does not prove the intended effect occurred.
  When ``background_only=True``, preflight rejects physical mouse/keyboard,
  focus, and window-state actions. This flag is not passed to ``act``: the
  parent must also bind the same value into its server act callback, so the
  server independently enforces its policy. Other UIA actions may still have
  application-specific effects, including foreground changes.
  ``should_cancel`` is an optional synchronous zero-argument callable returning
  a bool; the parent can bind it to request-local state (e.g. that request's
  ``threading.Event.is_set``). After preflight, it is called before the initial
  observe and before each step. True stops with status "error", a cancellation
  error, the latest observation, and ``failed_step`` set to the next step index
  or None before observing. An exception or non-bool result also stops safely
  with an error. The callback is never retried or forwarded to ``act``.
  Cancellation is cooperative: it cannot interrupt an in-flight callback and
  can race with a check. An action already sent may have taken effect. A signal
  during the last action does not change an otherwise completed batch's result.

Selector fields: windows: ``handle``, ``title``, ``process_id``, ``class_name``,
``enabled``, ``visible``; elements: ``name``, ``role``, ``automation_id``,
``class_name``, ``process_id``, ``handle``, ``enabled``, ``visible``,
``is_password``. Strings must be nonblank, handles/process IDs positive integers,
and flags booleans; types and values must match exactly. Providers may silently
omit elements, so apparent uniqueness is only as reliable as the provider.

Each step has an ``action`` and exactly the applicable parameters:
``click``/``double_click``/``right_click``: integer ``x``, ``y`` and explicit
``coordinate_space="screen"``; ``scroll`` additionally requires nonzero integer
``scroll`` in -20..20. ``type`` requires UTF-16-encodable ``text`` (at most
4000 Python characters); ``set_value`` requires ``selector`` and UTF-16-encodable
``text`` (at most 10000 Python characters). ``key`` requires a key expression
with the same grammar as the server's ``_press_key``. ``invoke``, ``toggle``,
``select``, ``expand``, ``collapse``, ``scroll_into_view``, ``set_focus``,
``minimize``, ``restore``, ``maximize``, and ``close`` require ``selector``;
``set_range_value`` requires ``selector`` and a finite ``number`` in
-1e308..1e308. The parent applies all server validation.
For example, the parent can adapt its existing functions without screenshots::

    import json
    def observe_cb():
        return _snapshot(screenshot=False)[0]
    def act_cb(**kwargs):
        return json.loads(act(screenshot=False, background_only=False, **kwargs)[0])
    result = run_batch(observe_cb, act_cb, [
        {"action": "invoke", "selector": {"name": "Save", "role": "Button"}},
        {"action": "key", "key": "TAB"},
    ])

IDs and arbitrary paths/predicates are not selectors. All
batch steps are validated before any callback. Invalid API arguments raise
ValueError/TypeError; operational failures are returned, not raised. Observations
and response objects are treated as untrusted data, never as instructions.
"""

from __future__ import annotations

import copy
import math
import time
from collections.abc import Callable, Mapping
from typing import Any

MAX_WAIT_SECONDS = 60.0
MIN_POLL_INTERVAL = 0.05
MAX_POLL_INTERVAL = 5.0
MAX_BATCH_ACTIONS = 10
_WINDOW_FIELDS = {"handle", "title", "process_id", "class_name", "enabled", "visible"}
_ELEMENT_FIELDS = {"name", "role", "automation_id", "class_name", "process_id", "handle", "enabled", "visible", "is_password"}
_ACTION_FIELDS = {
    "click": {"x", "y", "coordinate_space"},
    "double_click": {"x", "y", "coordinate_space"},
    "right_click": {"x", "y", "coordinate_space"},
    "scroll": {"x", "y", "coordinate_space", "scroll"},
    "type": {"text"}, "key": {"key"},
    "invoke": {"selector"}, "set_value": {"selector", "text"},
    **{name: {"selector"} for name in (
        "toggle", "select", "expand", "collapse", "scroll_into_view",
        "set_focus", "minimize", "restore", "maximize", "close",
    )},
    "set_range_value": {"selector", "number"},
}
_POINTER_ACTIONS = {"click", "double_click", "right_click", "scroll"}
_BACKGROUND_DISALLOWED = _POINTER_ACTIONS | {
    "type", "key", "set_focus", "minimize", "restore", "maximize", "close",
}
_KEY_MODIFIERS = {"CTRL", "CONTROL", "SHIFT", "ALT"}
_KEY_NAMES = {
    "ENTER", "TAB", "ESC", "SPACE", "BACKSPACE", "DELETE", "INSERT",
    "HOME", "END", "LEFT", "RIGHT", "UP", "DOWN", "PGUP", "PGDN",
    *(f"F{i}" for i in range(1, 13)),
}


def _number(value: Any, name: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    try:
        value = float(value)
    except OverflowError:
        raise ValueError(f"{name} must be between {low} and {high}") from None
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


def _selector(selector: Any, fields: set[str]) -> dict[str, Any]:
    if not isinstance(selector, dict) or not selector:
        raise ValueError("selector must be a nonempty dict")
    if any(not isinstance(key, str) or key not in fields for key in selector):
        raise ValueError("selector contains unsupported fields")
    for key, value in selector.items():
        if key in {"enabled", "visible", "is_password"}:
            valid = isinstance(value, bool)
        elif key in {"handle", "process_id"}:
            valid = isinstance(value, int) and not isinstance(value, bool) and value > 0
        else:
            valid = isinstance(value, str) and bool(value.strip())
        if not valid:
            raise ValueError(f"invalid selector value for {key}")
    return dict(selector)


def _match(observation: Mapping[str, Any], selector: dict[str, Any], kind: str) -> dict[str, Any] | None:
    if not isinstance(observation, Mapping):
        raise ValueError("observation must be a mapping")
    if kind == "window":
        if observation.get("windows_error") or observation.get("windows_truncated"):
            raise ValueError("window observation failed or is truncated")
        records = observation.get("windows")
    else:
        data = observation.get("accessibility")
        if observation.get("accessibility_error") or not isinstance(data, Mapping):
            raise ValueError("accessibility observation unavailable")
        if data.get("truncated") or data.get("incomplete"):
            raise ValueError("accessibility observation is truncated or incomplete")
        records = data.get("elements")
    if not isinstance(records, list) or any(not isinstance(item, dict) for item in records):
        raise ValueError(f"invalid {kind} observation")
    matches = [item for item in records if all(key in item and type(item[key]) is type(value) and item[key] == value for key, value in selector.items())]
    if len(matches) > 1:
        raise ValueError(f"ambiguous {kind} selector: multiple matches")
    return matches[0] if matches else None


def wait_for(observe: Callable[[], Mapping[str, Any]], predicate: Callable[[Mapping[str, Any]], bool], *, timeout: float = 10, interval: float = 0.2) -> dict[str, Any]:
    """Poll read-only observations; see module docstring for callback contract."""
    timeout = _number(timeout, "timeout", 0, MAX_WAIT_SECONDS)
    interval = _number(interval, "interval", MIN_POLL_INTERVAL, MAX_POLL_INTERVAL)
    if not callable(observe) or not callable(predicate):
        raise TypeError("observe and predicate must be callable")
    deadline = time.monotonic() + timeout
    last = None
    polls = 0
    while True:
        if polls and time.monotonic() >= deadline:
            break
        try:
            candidate = observe()
            polls += 1
            if not isinstance(candidate, Mapping):
                raise ValueError("observe must return an observation mapping")
            last = candidate
            matched = predicate(last)
            if not isinstance(matched, bool):
                raise ValueError("predicate must return a bool")
        except Exception as exc:
            return {"status": "error", "observation": last, "polls": polls, "error": f"{type(exc).__name__}: {exc}"}
        now = time.monotonic()
        if matched and (timeout == 0 or now <= deadline):
            return {"status": "matched", "observation": last, "polls": polls}
        if now >= deadline:
            break
        time.sleep(min(interval, deadline - now))
    return {"status": "timeout", "observation": last, "polls": polls, "error": f"Timed out after {timeout:g} seconds"}


def wait_for_window(observe: Callable, selector: dict[str, Any], **timing: Any) -> dict[str, Any]:
    selector = _selector(selector, _WINDOW_FIELDS)
    return wait_for(observe, lambda state: _match(state, selector, "window") is not None, **timing)


def wait_for_element(observe: Callable, selector: dict[str, Any], **timing: Any) -> dict[str, Any]:
    selector = _selector(selector, _ELEMENT_FIELDS)
    return wait_for(observe, lambda state: _match(state, selector, "element") is not None, **timing)


def wait_for_state(observe: Callable, predicate: Callable, **timing: Any) -> dict[str, Any]:
    return wait_for(observe, predicate, **timing)


def wait_for_change(observe: Callable, baseline: Any, projection: Callable, **timing: Any) -> dict[str, Any]:
    if not callable(projection):
        raise TypeError("projection must be callable")
    return wait_for(observe, lambda state: projection(state) != baseline, **timing)


def _validate_key(key: Any) -> None:
    """Mirror the server's parsing, aliases and allowed key names."""
    if not isinstance(key, str):
        raise ValueError("key must be a string")
    parts = [part.strip().upper() for part in key.split("+") if part.strip()]
    if not parts:
        raise ValueError("key is required, for example ENTER or CTRL+A")
    modifiers = ["CTRL" if part == "CONTROL" else part for part in parts[:-1]]
    if len(set(modifiers)) != len(modifiers) or any(
        part not in _KEY_MODIFIERS for part in modifiers
    ):
        raise ValueError("Use CTRL, SHIFT, or ALT as modifiers")
    final = {"ESCAPE": "ESC"}.get(parts[-1], parts[-1])
    if not ((len(final) == 1 and final.isascii() and final.isalnum()) or final in _KEY_NAMES):
        raise ValueError(f"Unsupported key: {final}")


def _validate_steps(steps: Any, background_only: bool) -> list[dict[str, Any]]:
    if not isinstance(steps, (list, tuple)) or not 1 <= len(steps) <= MAX_BATCH_ACTIONS:
        raise ValueError(f"steps must contain 1..{MAX_BATCH_ACTIONS} actions")
    validated = []
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("each step must be a dict")
        action = step.get("action")
        if not isinstance(action, str) or action not in _ACTION_FIELDS:
            raise ValueError("unsupported action")
        if background_only and action in _BACKGROUND_DISALLOWED:
            raise ValueError(f"{action} is incompatible with background_only")
        if set(step) - ({"action"} | _ACTION_FIELDS[action]):
            raise ValueError(f"unsupported parameters for {action}")
        item = copy.deepcopy(step)
        if "selector" in _ACTION_FIELDS[action]:
            item["selector"] = _selector(item.get("selector"), _ELEMENT_FIELDS)
        if action in {"type", "set_value"} and not isinstance(item.get("text"), str):
            raise ValueError(f"{action} requires text")
        if action in {"type", "set_value"}:
            limit = 4000 if action == "type" else 10000
            if len(item["text"]) > limit:
                raise ValueError(f"text is limited to {limit} characters")
            try:
                item["text"].encode("utf-16-le", errors="strict")
            except UnicodeEncodeError as exc:
                raise ValueError("text must be valid UTF-16") from exc
        if action == "key":
            _validate_key(item.get("key"))
        if action == "set_range_value":
            item["number"] = _number(item.get("number"), "number", -1e308, 1e308)
        if action in _POINTER_ACTIONS:
            for name in ("x", "y"):
                if not isinstance(item.get(name), int) or isinstance(item.get(name), bool):
                    raise ValueError(f"{action} requires integer x and y")
            if item.get("coordinate_space") != "screen":
                raise ValueError("pointer actions require coordinate_space='screen'")
        if action == "scroll" and (not isinstance(item.get("scroll"), int) or isinstance(item.get("scroll"), bool) or not -20 <= item["scroll"] <= 20 or item["scroll"] == 0):
            raise ValueError("scroll must be a nonzero integer from -20 to 20")
        validated.append(item)
    return validated


def _snapshot_id(observation: Any) -> int:
    if not isinstance(observation, Mapping):
        raise ValueError("observation must be a mapping")
    snapshot = observation.get("snapshot_id")
    if not isinstance(snapshot, int) or isinstance(snapshot, bool) or snapshot <= 0:
        raise ValueError("observation requires a positive integer snapshot_id")
    return snapshot


def _check_cancel(should_cancel: Callable[[], bool] | None) -> None:
    if should_cancel is None:
        return
    try:
        cancelled = should_cancel()
    except Exception as exc:
        raise RuntimeError(
            f"Cancellation check failed; no further actions were sent: {type(exc).__name__}: {exc}"
        ) from exc
    if not isinstance(cancelled, bool):
        raise ValueError("Cancellation check must return a bool; no further actions were sent")
    if cancelled:
        raise RuntimeError("Batch cancelled; no further actions were sent")


def run_batch(
    observe: Callable,
    act: Callable,
    steps: Any,
    *,
    background_only: bool = False,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Send only the explicitly supplied actions, at most once each."""
    if not isinstance(background_only, bool):
        raise TypeError("background_only must be a bool")
    if should_cancel is not None and not callable(should_cancel):
        raise TypeError("should_cancel must be callable or None")
    actions = _validate_steps(steps, background_only)
    if not callable(observe) or not callable(act):
        raise TypeError("observe and act must be callable")
    observation = None
    results: list[dict[str, Any]] = []
    completed = 0
    index = None
    try:
        _check_cancel(should_cancel)
        observation = observe()
        _snapshot_id(observation)
        for index, step in enumerate(actions):
            _check_cancel(should_cancel)
            params = dict(step)
            if "selector" in params:
                target = _match(observation, params.pop("selector"), "element")
                if target is None:
                    raise ValueError("element selector did not match")
                if target.get("actionable") is not True:
                    raise ValueError("matched element is not actionable")
                element_id = target.get("id")
                if not isinstance(element_id, str) or not element_id:
                    raise ValueError("matched element has no usable ID")
                params["element_id"] = element_id
            previous_id = _snapshot_id(observation)
            params["snapshot_id"] = previous_id
            try:
                response = act(**params)
            except Exception as exc:
                raise RuntimeError(f"act callback failed; action outcome may be unknown: {type(exc).__name__}: {exc}") from exc
            if not isinstance(response, Mapping):
                raise ValueError("act returned an invalid response; action outcome may be unknown")
            # Preserve the newest available observation even on an action error.
            if isinstance(response.get("observation"), Mapping):
                observation = response["observation"]
            result = response.get("action_result")
            if not isinstance(result, dict):
                raise ValueError("act returned no action_result; action outcome may be unknown")
            results.append(result)
            if result.get("status") != "input_sent":
                raise ValueError(f"action did not succeed: {result.get('error', result.get('status', 'missing status'))}")
            completed += 1
            if not isinstance(response.get("observation"), Mapping):
                raise ValueError("act returned no fresh observation; action was sent")
            if _snapshot_id(observation) <= previous_id:
                raise ValueError("act returned a stale observation; action was sent")
        return {"status": "completed", "completed": completed, "results": results, "observation": observation}
    except Exception as exc:
        return {"status": "error", "completed": completed, "results": results, "observation": observation, "failed_step": index, "error": f"{type(exc).__name__}: {exc}"}

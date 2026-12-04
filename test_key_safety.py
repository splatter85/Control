"""Fake-only tests for guarded shortcut dispatch; no physical input."""
import unittest
from unittest.mock import Mock, patch
import control_server as server


class GuardedKeys(unittest.TestCase):
    def test_stops_on_focus_change_and_releases_held_modifier(self):
        events = []
        class Key:
            def __init__(self, key, down=True, up=True):
                self.key, self.down, self.up = key, down, up
            def run(self):
                events.append((self.key, self.down, self.up))
        keys = [Key("ctrl", True, False), Key("a"), Key("ctrl", False, True)]
        keyboard = Mock()
        keyboard.parse_keys.return_value = keys
        with patch.object(server, "keyboard", keyboard), \
             patch.object(server, "_targeter", Mock()), \
             patch.object(server, "_check_foreground", side_effect=[None, ValueError("focus changed")]):
            with self.assertRaisesRegex(ValueError, "focus changed"):
                server._press_key("CTRL+A", object())
        self.assertEqual(events, [("ctrl", True, False), ("ctrl", False, True)])

    def test_cleanup_releases_trigger_when_down_reports_failure(self):
        events = []
        class Key:
            def __init__(self, key, down=True, up=True):
                self.key, self.down, self.up = key, down, up
            def run(self):
                events.append((self.key, self.down, self.up))
                if self.key == "a" and self.down:
                    raise RuntimeError("dispatch failed")
        keyboard = Mock()
        keyboard.parse_keys.return_value = [Key("ctrl", True, False), Key("a")]
        with patch.object(server, "keyboard", keyboard), \
             patch.object(server, "_targeter", Mock()), patch.object(server, "_check_foreground"):
            with self.assertRaisesRegex(RuntimeError, "dispatch failed"):
                server._press_key("CTRL+A", object())
        self.assertEqual(events, [("ctrl", True, False), ("a", True, False),
                                  ("a", False, True), ("ctrl", False, True)])

    def test_duplicate_modifier_aliases_are_rejected_before_dispatch(self):
        with self.assertRaises(ValueError):
            server._press_key("CTRL+CONTROL+A")

if __name__ == "__main__":
    unittest.main()

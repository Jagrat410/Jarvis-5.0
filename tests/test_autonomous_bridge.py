import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engines.autonomous_bridge import AutonomousBridge, is_multistep_goal


class AutonomousBridgeTests(unittest.TestCase):
    def test_requires_explicit_sequence_or_multiple_numbered_steps(self):
        self.assertTrue(is_multistep_goal("Find three options, then compare them"))
        self.assertTrue(is_multistep_goal("1. Find options\n2. Compare prices"))
        self.assertFalse(is_multistep_goal("Open the calculator"))
        self.assertFalse(is_multistep_goal("Find the date and time"))

    def test_single_step_is_rejected_without_starting_worker(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            bridge = AutonomousBridge(
                on_update=lambda _message: None,
                mvp_root=Path(temp_dir),
            )
            self.assertFalse(bridge.submit("Open the calculator"))
            self.assertIsNone(bridge._process)

    def test_missing_mvp_runtime_is_reported_without_starting_worker(self):
        messages = []
        with tempfile.TemporaryDirectory() as temp_dir:
            bridge = AutonomousBridge(
                on_update=messages.append,
                mvp_root=Path(temp_dir),
            )
            self.assertFalse(bridge.submit("Find options, then compare prices"))
            self.assertIsNone(bridge._process)
        self.assertIn("jarvis-mvp/core/jarvis_brain.py", messages[0])

    def test_waiting_for_user_is_not_polled_as_running(self):
        self.assertFalse(AutonomousBridge._is_running({
            "status": "working",
            "requires_user_response": True,
        }))
        self.assertTrue(AutonomousBridge._is_running({
            "status": "in_progress",
            "requires_user_response": False,
        }))

    def test_worker_environment_does_not_inherit_real_session_opt_ins(self):
        with patch.dict("os.environ", {
            "JARVIS_ENABLE_REAL_SESSION": "1",
            "JARVIS_ENABLE_REAL_COMPUTER_E2E": "1",
            "JARVIS_ENABLE_REAL_EXTERNAL_E2E": "1",
            "JARVIS_REAL_CONTROLLED": "1",
        }):
            environment = AutonomousBridge._worker_environment()
        self.assertEqual(environment["JARVIS_MODE"], "text")
        self.assertEqual(environment["JARVIS_ENABLE_REAL_SESSION"], "0")
        self.assertEqual(environment["JARVIS_ENABLE_REAL_COMPUTER_E2E"], "0")
        self.assertEqual(environment["JARVIS_ENABLE_REAL_EXTERNAL_E2E"], "0")
        self.assertEqual(environment["JARVIS_REAL_CONTROLLED"], "0")


if __name__ == "__main__":
    unittest.main()

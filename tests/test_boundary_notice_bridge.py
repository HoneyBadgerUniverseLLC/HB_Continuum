"""Keep the desktop encryption acknowledgement IPC wired to the engine."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class BoundaryNoticeBridgeTest(unittest.TestCase):
    def test_desktop_acknowledgement_command_is_registered(self):
        app = (ROOT / "frontend/src/App.vue").read_text()
        rust = (ROOT / "src-tauri/src/lib.rs").read_text()
        self.assertIn('invoke("acknowledge_boundary_notice")', app)
        self.assertRegex(
            rust,
            r'#\[tauri::command\]\s*fn acknowledge_boundary_notice\('
        )
        self.assertIn('call(&state, "acknowledge_boundary_notice", json!({}))', rust)
        handler = rust.split("tauri::generate_handler![", 1)[1].split("])", 1)[0]
        self.assertIsNotNone(re.search(r'\backnowledge_boundary_notice\b', handler))

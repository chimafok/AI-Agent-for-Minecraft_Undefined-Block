"""CI guard: no module function may be dead code.

The framework shipped with 18 dead helpers (navigation._detour had never been
called at all) because "all modules are wired" was verified by memory instead
of by a check.  This test makes that check automatic: if somebody adds a
function nobody calls, the suite fails.
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

HARNESS = Path(__file__).resolve().parent.parent
AUDIT = HARNESS / "audit_wiring.py"


class NoDeadCodeTest(unittest.TestCase):
    def test_no_dead_functions(self):
        result = subprocess.run(
            [sys.executable, "-B", str(AUDIT)],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        output = (result.stdout or "") + (result.stderr or "")
        self.assertNotIn("❌", output,
                         "dead code found in the framework:\n" + output)
        self.assertIn("没有死代码", output, output)


if __name__ == "__main__":
    unittest.main()

"""CI guard: report dead code, never fail on the known kept-for-later helpers.

History: the framework once deleted 12 helpers purely because a static scan
found no caller.  Several were meant for future wiring, so deleting them was
wrong.  The rule now: the audit REPORT is informational, and only NEW dead
functions (not in KEPT) fail the test - a human decides what gets removed.
"""
import subprocess
import sys
import unittest
from pathlib import Path

HARNESS = Path(__file__).resolve().parent.parent
AUDIT = HARNESS / "audit_wiring.py"

# Deliberately kept even without a caller: written for features that are not
# wired yet, or public helpers other code (tests/tools) may use.
KEPT = {
    "_tool_ok", "_tool_ok_legacy", "read_latest", "reset_search_stage",
    "_yaw_from", "depth_below_sea", "stack_score", "best_stack_block",
    "at_surface", "is_station", "is_landmark", "is_remembered",
}


class NoDeadCodeTest(unittest.TestCase):
    def test_no_new_dead_functions(self):
        result = subprocess.run(
            [sys.executable, "-B", str(AUDIT)],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        output = (result.stdout or "") + (result.stderr or "")
        if "没有死代码" in output:
            return
        # parse "  file.py:12  name" lines
        found = []
        for line in output.splitlines():
            line = line.strip()
            if ":" in line and not line.startswith("❌"):
                name = line.rsplit(None, 1)[-1] if " " in line else ""
                if name:
                    found.append(name)
        new_dead = [n for n in found if n not in KEPT]
        self.assertEqual(new_dead, [],
                         "new dead functions appeared (wire them or add to "
                         "KEPT with a reason):\n" + output)


if __name__ == "__main__":
    unittest.main()

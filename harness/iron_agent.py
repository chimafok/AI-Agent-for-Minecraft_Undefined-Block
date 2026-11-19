"""Compatibility command for the raw iron objective."""

import sys

from mcagent.runner import main as run


if __name__ == "__main__":
    raise SystemExit(run(["--live", "--goal-item", "raw_iron", "--max-steps", "500",
                          "--max-seconds", "2700", "--log", "iron_run.jsonl", *sys.argv[1:]]))

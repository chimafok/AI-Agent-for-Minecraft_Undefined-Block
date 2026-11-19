"""Compatibility command for running a named skill objective."""

import argparse
from pathlib import Path

from mcagent.runner import main as run


STAGES = {"logs": "wooden_pickaxe", "stone": "stone_pickaxe", "iron": "raw_iron", "coal": "coal"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=sorted(STAGES))
    parser.add_argument("--steps", type=int, default=60)
    parser.add_argument("--seconds", type=int, default=900)
    parser.add_argument("--log", type=Path)
    args = parser.parse_args(argv)
    return run(["--live", "--planning-mode", "llm", "--goal-item", STAGES[args.stage],
                "--max-steps", str(args.steps), "--max-seconds", str(args.seconds),
                "--log", str(args.log or Path(f"llm-{args.stage}.jsonl"))])


if __name__ == "__main__":
    raise SystemExit(main())

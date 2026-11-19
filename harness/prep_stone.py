"""Compatibility command for the stone pickaxe objective."""

import argparse

from mcagent.runner import main as run


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("steps", nargs="?", type=int, default=30)
    parser.add_argument("seconds", nargs="?", type=int, default=600)
    args = parser.parse_args(argv)
    return run(["--live", "--goal-item", "stone_pickaxe", "--max-steps", str(args.steps),
                "--max-seconds", str(args.seconds), "--log", "llm-stone.jsonl"])


if __name__ == "__main__":
    raise SystemExit(main())

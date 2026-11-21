"""Field test for the pure-control navigator/digger.

Fixed route (user-specified, x y z):
  1. walk to (-106, 73, -1295)
  2. walk to (-105, 60, -1220)        <- 13 blocks down: staircase
  3. dig the log at (-117, 63, -1221)

Run:  python -B control_nav_field_test.py
Prints one JSON line per step plus a position trace every second.
"""
import json
import sys
import time
import threading

sys.path.insert(0, ".")

from mcagent.api import MinecraftClient          # noqa: E402
from mcagent.modules import api_action           # noqa: E402
from mcagent.modules import control_nav as cn    # noqa: E402

ROUTE = [
    ("walk", [-106, 68, -1295], 120),
    ("walk", [-105, 62, -1220], 150),
    ("dig", [-117, 63, -1221], 20),
]

API_URL = "http://127.0.0.1:18900/api/v1"


def log(**kw):
    kw.setdefault("t", round(time.time(), 2))
    print(json.dumps(kw, ensure_ascii=False), flush=True)


def wait_ready(api, timeout=40):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            st = api.observe("status", None) or {}
            if st.get("pos"):
                return st
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    return {}


def main():
    api = MinecraftClient(API_URL)
    api.login("Test_Bot", "change-me")
    st = wait_ready(api)
    pos = st.get("pos")
    log(event="start", pos=pos, hp=st.get("health"), food=st.get("food"))
    if not pos:
        log(event="offline")
        return 2

    runner = api_action.ActionRunner(api)
    ctl = cn.Controller(runner)

    trace = {"running": True}

    def sampler():
        last = None
        while trace["running"]:
            try:
                p = (api.observe("status", None) or {}).get("pos")
            except Exception:  # noqa: BLE001
                p = None
            if p and p != last:
                log(event="pos", pos=[round(v, 1) for v in p])
                last = p
            time.sleep(1.0)

    t = threading.Thread(target=sampler, daemon=True)
    t.start()

    results = []
    for i, (kind, target, timeout) in enumerate(ROUTE, 1):
        before = (api.observe("status", None) or {}).get("pos")
        t0 = time.time()
        if kind == "walk":
            out = ctl.move_to(target, timeout_s=timeout)
        else:
            out = ctl.dig(target, max_s=timeout)
        after = (api.observe("status", None) or {}).get("pos")
        elapsed = round(time.time() - t0, 1)
        moved = round(cn.dist(before, after), 1) if before and after else None
        rec = {"step": i, "kind": kind, "target": target,
               "status": out.get("status"),
               "error": (out.get("error") or {}).get("code"),
               "took_s": elapsed, "from": before, "to": after,
               "moved": moved}
        results.append(rec)
        log(event="step", **rec)
        if out.get("status") != "success":
            log(event="abort", step=i, error=out.get("error"))
            break

    trace["running"] = False
    time.sleep(1.2)
    inv = api.observe("inventory", None) or {}
    counts = inv.get("counts") or {}
    if not counts:
        for item in inv.get("items") or []:
            n = item.get("name")
            if n:
                counts[n] = counts.get(n, 0) + int(
                    item.get("count", item.get("amount", 1)) or 1)
    log(event="summary", results=results, final_pos=(api.observe("status", None) or {}).get("pos"),
        bag={k: v for k, v in counts.items() if v})
    # Do NOT api.close()/logout here: the bridge destroys the bot
    # session on logout and the bot leaves the world.
    return 0


if __name__ == "__main__":
    sys.exit(main())

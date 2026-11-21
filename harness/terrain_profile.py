"""Terrain profile scan: start -> target, sample the ground height every N blocks.

Read-only: it never moves the bot.  Used to confirm a route is feasible before
committing to it (two hills with a valley in between need stair-climbing, not
just walking).
"""
import json
import sys

sys.path.insert(0, ".")

from session_helper import connect        # noqa: E402

PROFILE = [
    ([-64, 72, -1306], [-106, 68, -1295]),
]


def ground_at(api, x, z, *, top=1, bottom=-20):
    """Highest non-air block at (x, *) within [bottom, top]."""
    pos = api.observe("status", None) or {}
    base = pos.get("pos")
    if not base:
        return None, None, None
    y0 = int(round(base[1])) + top
    for y in range(y0, y0 - 40, -1):
        try:
            name = str((api.observe("get_block", {"pos": [x, y, z]}) or {})
                       .get("name") or "")
        except Exception:  # noqa: BLE001
            name = ""
        if name and name not in ("air", "cave_air", "void_air"):
            return y, name, y0
    return None, None, y0


def main():
    api = connect()
    st = api.observe("status", None) or {}
    pos = st.get("pos")
    print(json.dumps({"event": "start", "pos": pos}, ensure_ascii=False))
    if not pos:
        print(json.dumps({"event": "offline"}))
        return 2

    for start, target in PROFILE:
        sx, sy, sz = start
        tx, ty, tz = target
        dist = max(abs(tx - sx), abs(tz - sz))
        print(json.dumps({"event": "route", "from": start, "to": target,
                          "dist": dist}, ensure_ascii=False))
        profile = []
        step = 3
        for i in range(0, dist + 1, step):
            t = i / dist
            x = int(round(sx + (tx - sx) * t))
            z = int(round(sz + (tz - sz) * t))
            y, name, _ = ground_at(api, x, z)
            profile.append({"x": x, "z": z, "ground_y": y, "block": name})
        print(json.dumps({"event": "profile", "points": profile},
                         ensure_ascii=False))

        # simple feasibility analysis
        heights = [p["ground_y"] for p in profile if p["ground_y"] is not None]
        names = [p["block"] for p in profile]
        print(json.dumps({
            "event": "analysis",
            "min_y": min(heights) if heights else None,
            "max_y": max(heights) if heights else None,
            "drop": (heights[0] - min(heights)) if heights else None,
            "climb": (heights[-1] - min(heights)) if heights else None,
            "danger": sorted({n for n in names if n in
                              ("water", "flowing_water", "lava",
                               "flowing_lava")}),
        }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

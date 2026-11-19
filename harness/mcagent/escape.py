"""Trapped-self-rescue: probe the immediate blocks, then decide which way out.

Ownership, because this spans all three members
------------------------------------------------
* **A (perception)** owns the single-block query: ``client.observe("get_block")``.
  Nothing here invents block data; every cell comes from that endpoint.
* **B (this module + strategy)** decides the plan: what the neighbourhood looks
  like, which kind of trap it is, and which face to dig.
* **C (execution)** owns when to call it and the actual ``dig``/``place``
  through its action path.  The runner calls ``rescue_decision`` only after a
  move has failed, so the probe cost (a handful of round-trips) is paid on the
  rare stuck step, never on the normal loop.

The probe is deliberately tiny -- seven cells around the bot -- because every
cell is one HTTP round-trip.  Seven cells are enough to tell apart the traps
that actually happen: a roofed pit, an open floor, and a walled box.
"""
from __future__ import annotations

import math

from .api import MinecraftError, TransportError

AIR = None  # unknown
_AIR_NAMES = {"air", "cave_air", "void_air"}
_SOLID_DANGER = {"lava", "water", "fire", "soul_fire", "magma_block", "bedrock"}

# order matters: used for the prompt-facing summary too
PROBE_OFFSETS = (
    (0, -1, 0),   # underfoot
    (0, 1, 0),    # head
    (0, 2, 0),    # one above the head
    (1, 0, 0), (-1, 0, 0),
    (0, 0, 1), (0, 0, -1),
)


def _cell_name(api, pos):
    try:
        result = api.observe("get_block", {"pos": [int(math.floor(v)) for v in pos]})
    except (MinecraftError, TransportError):
        return AIR
    name = result.get("name")
    return name if isinstance(name, str) else AIR


def probe(api, pos):
    """Return {offset: block name or None} around ``pos``.

    ``None`` means "could not be read", which must never be treated as air.
    """
    grid = {}
    for offset in PROBE_OFFSETS:
        target = [pos[0] + offset[0], pos[1] + offset[1], pos[2] + offset[2]]
        grid[offset] = _cell_name(api, target)
    return grid


def is_air(name):
    return isinstance(name, str) and name in _AIR_NAMES


def is_danger(name):
    return isinstance(name, str) and name in _SOLID_DANGER


def diagnose(grid):
    """Classify the trap and name the face to dig.

    Returns ``(kind, direction, target_offset)`` where ``direction`` is one of
    up / down / side and ``target_offset`` is the cell to break.
    """
    under = grid.get((0, -1, 0))
    head = grid.get((0, 1, 0))
    above = grid.get((0, 2, 0))
    sides = {(dx, dy, dz): grid.get((dx, dy, dz))
             for dx, dy, dz in ((1, 0, 0), (-1, 0, 0), (0, 0, 1), (0, 0, -1))}

    if is_danger(under):
        # Standing on lava/water: never dig into it.
        return "danger_below", "side", _first_solid(sides) or (1, 0, 0)

    # Floor missing but something solid overhead: a roofed pit, the classic trap.
    if is_air(under) and (isinstance(head, str) or isinstance(above, str)):
        if isinstance(head, str) and not is_air(head):
            return "roofed_pit", "up", (0, 1, 0)
        return "roofed_pit", "up", (0, 2, 0)

    # Floor present: the normal move is to sink a stair down and out.
    if under is AIR:
        return "unreadable_floor", "side", _first_solid(sides) or (1, 0, 0)
    if isinstance(under, str) and not is_air(under):
        if all(isinstance(v, str) and not is_air(v) for v in sides.values()):
            return "boxed_in", "side", _first_solid(sides) or (1, 0, 0)
        # Floor missing underfoot: digging further down is exactly how the bot
        # fell into a shaft it cannot leave.  Break upward instead and climb
        # back to a level it can walk from.
        return "open_floor", "up", (0, 1, 0)

    side = _first_solid(sides)
    if side:
        return "walled_in", "side", side
    return "unknown", "up", (0, 1, 0)


def _first_solid(sides):
    for offset, name in sides.items():
        if isinstance(name, str) and not is_air(name) and not is_danger(name):
            return offset
    return None


def rescue_decision(api, pos):
    """Probe around ``pos`` and produce a dig decision that breaks the trap.

    Returns ``(decision, diagnosis)``; ``decision`` is None only when even the
    probe could not read a single neighbour.
    """
    if not (isinstance(pos, list) and len(pos) == 3):
        return None, {"kind": "no_position"}
    grid = probe(api, pos)
    if all(name is AIR for name in grid.values()):
        return None, {"kind": "probe_failed", "grid": {}}
    kind, direction, offset = diagnose(grid)
    if offset is None:
        return None, {"kind": kind, "direction": direction, "grid": _brief(grid)}
    # Block coordinates are floored, not rounded: a bot at z=-12236.5 stands
    # in the block z=-12237, and rounding would dig a diagonal neighbour.
    base = [int(math.floor(v)) for v in pos]
    target = [base[0] + offset[0], base[1] + offset[1], base[2] + offset[2]]
    decision = {"reason": f"rescue[{kind}]: dig {direction} out",
                "action": "dig", "args": {"pos": target, "collect": True}}
    return decision, {"kind": kind, "direction": direction,
                      "target": target, "grid": _brief(grid)}


def _brief(grid):
    labels = {(0, -1, 0): "under", (0, 1, 0): "head", (0, 2, 0): "above",
              (1, 0, 0): "+x", (-1, 0, 0): "-x", (0, 0, 1): "+z", (0, 0, -1): "-z"}
    return {labels.get(offset, str(offset)): name for offset, name in grid.items()}

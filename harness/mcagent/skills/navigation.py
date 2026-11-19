"""Generate nearby horizontal destinations for the API's pathfinder."""
from math import floor


def chunk_at(pos):
    return floor(pos[0] / 16), floor(pos[2] / 16)


def scout_destinations(pos):
    x, z = chunk_at(pos)
    return [((x + dx) * 16 + 8, (z + dz) * 16 + 8)
            for dx, dz in ((1, 0), (0, 1), (-1, 0), (0, -1))]

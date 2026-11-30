from dataclasses import dataclass
from functools import cached_property

from .navigation import adjacent_stands, protected_walk_cells


@dataclass(frozen=True)
class WorkbenchTrail:
    table: tuple
    stands: tuple

    @cached_property
    def protected(self):
        cells = {(x, y + offset, z) for x, y, z in self.stands for offset in (-1, 0, 1)}
        for origin, landing in zip(self.stands, self.stands[1:]):
            cells.update(protected_walk_cells(origin, landing))
        return frozenset(cells)

    def updated(self, origin, landings):
        if origin not in self.stands:
            if len(landings) == 1 and landings[0] in self.stands:
                return WorkbenchTrail(self.table, self.stands[:self.stands.index(landings[0]) + 1])
            return self
        trail = list(self.stands[:self.stands.index(origin) + 1])
        for landing in landings:
            if landing in trail:
                del trail[trail.index(landing) + 1:]
            else:
                trail.append(landing)
        return WorkbenchTrail(self.table, tuple(trail))

    def return_stands(self, origin):
        if origin in self.stands:
            return self.stands[:self.stands.index(origin)][::-1]
        return tuple(stand for stand in self.stands if adjacent_stands(origin, stand))

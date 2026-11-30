from dataclasses import dataclass

from .world import cell, position


@dataclass(frozen=True)
class DroppedItem:
    name: str
    pos: tuple
    entity: int | None
    count: int | None

    @property
    def key(self):
        return self.entity if self.entity is not None else (self.name, cell(self.pos))


def item_drops(entities):
    for entity in entities:
        stack = entity.get("item")
        if not isinstance(stack, str):
            continue
        name, separator, count = stack.rpartition("x")
        pos = position(entity.get("pos"))
        if not separator or pos is None:
            continue
        ident = entity.get("id")
        yield DroppedItem(name, pos, ident if type(ident) is int else None,
                          int(count) if count.isdecimal() else None)


def collectible_drops(entities):
    return (drop for drop in item_drops(entities) if drop.count)

from dataclasses import asdict, dataclass, field

LEGACY_PASSAGE_SUMMARY = "进入已确认干燥的贯通矿道"
FOOD_SUPPLY = "food_supply"
INVENTORY_CLEANUP = "inventory_cleanup"
PASSAGE_SHELL_CLEARANCE = "passage_shell_clearance"


@dataclass(frozen=True)
class Action:
    name: str
    args: dict
    summary: str
    verify: str
    item: str = ""
    amount: int = 1
    block: str = ""
    emergency: bool = False
    evidence: tuple = field(default_factory=tuple)
    target_entity: int | None = None
    route: dict | None = None
    projectile: int | None = None
    purpose: str = ""
    drop_entity: int | None = None
    food_supply: bool = False

    def serialize(self):
        return asdict(self)

    @property
    def retreat_press(self):
        return (self.name == "control" and self.emergency and self.target_entity is None
                and self.verify in {"sprint", "evade", "burst"} and bool(self.evidence))

    @property
    def destination(self):
        if self.route and self.route.get("target"):
            return tuple(self.route["target"])
        return self.evidence


def recorded_action(entry):
    fields = dict(entry["action"])
    # Old exploration flags did not prove that a passage had been excavated.
    fields.pop("mine_entrance", None)
    fields.pop("mine_return_from", None)
    if fields["name"] == "move_to" and not fields.get("purpose") and fields.get("summary") == LEGACY_PASSAGE_SUMMARY:
        fields["purpose"] = "passage_entry"
    return Action(**fields)

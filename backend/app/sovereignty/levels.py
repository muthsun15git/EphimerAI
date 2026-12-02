LEVELS = ("public", "internal", "restricted")
PUBLIC, INTERNAL, RESTRICTED = LEVELS


def parse_level(raw: object, default: str = INTERNAL) -> str:
    return raw if isinstance(raw, str) and raw in LEVELS else default


def higher(a: str, b: str) -> str:
    return a if LEVELS.index(parse_level(a)) >= LEVELS.index(parse_level(b)) else b

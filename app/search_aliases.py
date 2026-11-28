"""Query aliases for search (spec section 8). New entries come from search_miss data.

Keys are single normalized tokens; values are replacement text (normalized again by the caller).
"""

ALIASES: dict[str, str] = {
    "chevy": "chevrolet",
    "vw": "volkswagen",
    "merc": "mercedes-benz",
    "mercedes": "mercedes-benz",
    "benz": "mercedes-benz",
    "landrover": "land rover",
    "caddy": "cadillac",
    "beemer": "bmw",
    "bimmer": "bmw",
    "alfa": "alfa romeo",
    "rangerover": "range rover",
}


def apply_aliases(normalized: str) -> str:
    """Replace whole whitespace-separated tokens that have an alias."""
    return " ".join(ALIASES.get(token, token) for token in normalized.split())

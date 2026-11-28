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


def _compact(text: str) -> str:
    return "".join(ch for ch in text if ch.isalnum())


def apply_aliases(normalized: str) -> str:
    """Replace whole whitespace-separated tokens that have an alias.

    When the query already spells the expansion out over this token and the next one ("mercedes
    benz", "alfa romeo"), both tokens become the expansion once, so the make is not doubled.
    """
    tokens = normalized.split()
    out, i = [], 0
    while i < len(tokens):
        token = tokens[i]
        alias = ALIASES.get(token)
        if alias and i + 1 < len(tokens) and _compact(token + tokens[i + 1]) == _compact(alias):
            out.append(alias)
            i += 2
            continue
        out.append(alias or token)
        i += 1
    return " ".join(out)

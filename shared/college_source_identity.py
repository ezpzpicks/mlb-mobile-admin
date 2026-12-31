"""Cross-provider exact college-school identity (same artifact as public collector)."""
import json
from pathlib import Path
import re
import unicodedata

_REGISTRY = json.loads((Path(__file__).parent / "data" / "collegeSourceIdentity.json").read_text())

def college_source_key(value):
    text = unicodedata.normalize("NFKD", str(value or "").lower())
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).replace("&", " and ")
    text = re.sub(r"\b(?:saint|state)\b", "st", text)
    return re.sub(r"[^a-z0-9]", "", text)

def _index(sport):
    rows = _REGISTRY[sport]
    result = {}
    for school_id, row in rows.items():
        for alias in [row["name"], *row["aliases"], *row["scoresAndOdds"], *row["covers"]]:
            key = college_source_key(alias)
            if key:
                result.setdefault(key, set()).add(school_id)
    return result

_INDEX = {sport: _index(sport) for sport in ("NCAAM", "NCAAF")}

def college_source_id(sport, value):
    ids = _INDEX[sport].get(college_source_key(value), set())
    return next(iter(ids)) if len(ids) == 1 else None

def college_source_name(sport, value):
    school_id = college_source_id(sport, value)
    return _REGISTRY[sport][school_id]["name"] if school_id else None

def college_aliases_for_id(sport, school_id):
    row = _REGISTRY[sport].get(str(school_id))
    return list(row["aliases"]) if row else []

def matches_college_source_id(sport, value, school_id, official_aliases=()):
    school_id = str(school_id)
    key = college_source_key(value)
    if not key or school_id not in _REGISTRY[sport]:
        return False
    known = _INDEX[sport].get(key)
    if known is not None:
        return known == {school_id}
    return any(college_source_key(alias) == key for alias in official_aliases)

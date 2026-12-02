"""Qualify repeatable, watched choreography with independent creator evidence."""
import re
from decimal import Decimal
from urllib.parse import urlsplit

COUNT = re.compile(r'(?P<number>(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)\s*(?P<unit>[KMB万亿]?)(?P<plus>\+?)', re.I)
MULTIPLIERS = {'': 1, 'K': 1000, 'M': 1000000, 'B': 1000000000, '万': 10000, '亿': 100000000}


class PublicPageError(Exception):
    """Expected invalid public-page input."""


def canonical_video(value):
    if not isinstance(value, str):
        raise PublicPageError("Expected a complete TikTok video URL.")
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError:
        raise PublicPageError("Invalid video URL.") from None
    if (parsed.scheme != "https" or parsed.hostname not in ("www.tiktok.com", "tiktok.com")
            or parsed.username or parsed.password or port not in (None, 443)):
        raise PublicPageError("Expected an HTTPS TikTok video URL.")
    match = re.fullmatch(r"/@([A-Za-z0-9_.-]{1,100})/video/([0-9]{10,25})/?", parsed.path)
    if not match:
        raise PublicPageError("Only individual TikTok video links are accepted.")
    author, ident = match.groups()
    return f"https://www.tiktok.com/@{author}/video/{ident}", author, ident


def observed_count_reaches(label, count, minimum):
    if type(count) not in (int, float) or not minimum <= count <= 10**15:
        return False
    if not isinstance(label, str) or len(label) > 40:
        return False
    match = COUNT.fullmatch(label.strip())
    if not match:
        return False
    number, unit, plus = match.groups()
    if not unit and '.' in number:
        return False
    scale = MULTIPLIERS[unit.upper()]
    shown = Decimal(number.replace(',', '')) * scale
    if shown != count:
        return False
    if not unit or plus:  # Precise integer, or the page explicitly shows a floor.
        return True
    decimals = len(number.partition('.')[2])
    rounding_margin = Decimal(scale).scaleb(-decimals) / 2
    return shown - rounding_margin >= minimum


def observed_count_matches(label, count):
    """Check optional displayed metrics for consistency, never for popularity."""
    if type(count) not in (int, float) or not 0 <= count <= 10**15 or not isinstance(label, str):
        return False
    match = COUNT.fullmatch(label.strip())
    if not match:
        return False
    number, unit, _ = match.groups()
    if not unit and '.' in number:
        return False
    return Decimal(number.replace(',', '')) * MULTIPLIERS[unit.upper()] == count


def verified_peers(row):
    if not isinstance(row, dict) or not isinstance(row.get('related_videos'), list):
        return []
    try:
        _, author, original = canonical_video(row.get('url'))
    except PublicPageError:
        return []
    authors, ids, peers = {author.lower()}, {original}, []
    for observation in row['related_videos']:
        if not isinstance(observation, dict) or observation.get('original_watched') is not True or observation.get('same_pattern') is not True:
            continue
        note = observation.get('note')
        if not isinstance(note, str) or not note.strip():
            continue
        try:
            url, other, ident = canonical_video(observation.get('url'))
        except PublicPageError:
            continue
        if other.lower() in authors or ident in ids:
            continue
        authors.add(other.lower())
        ids.add(ident)
        peers.append({'url': url, 'creator': other, 'note': note.strip()})
    return peers


def reproducible_observation(row):
    """Observed feasibility is not a claim that a paid generation has succeeded."""
    if not isinstance(row, dict):
        return False
    checks = row.get('checks')
    return (row.get('original_watched') is True and row.get('kind') in ('hands', 'transition')
            and isinstance(row.get('motion_summary'), str) and bool(row['motion_summary'].strip())
            and isinstance(row.get('recreation_notes'), str) and bool(row['recreation_notes'].strip())
            and isinstance(checks, dict) and type(checks.get('solo')) is bool
            and (checks.get('repetitive') is True or checks.get('fixed_camera') is True))


def participant_count(row):
    """Return observed performers, never infer exactly two from legacy solo=False."""
    if not isinstance(row, dict) or row.get('original_watched') is not True:
        return None
    checks = row.get('checks')
    if not isinstance(checks, dict) or type(checks.get('solo')) is not bool:
        return None
    count = row.get('participant_count')
    if count is None:
        return 1 if checks['solo'] is True else None
    if type(count) is not int or not 1 <= count <= 20 or checks['solo'] != (count == 1):
        return None
    return count


def collection_eligible(row):
    """Current scope: male-role solo motion, or exactly two-person dance.

    material_group describes role suitability, not the source person's gender.
    Duo casting is an editorial choice and does not require a material group.
    """
    count = participant_count(row)
    return (count == 1 and row.get('material_group') == 'male' and row.get('kind') in ('hands', 'transition')
            or count == 2 and row.get('kind') == 'hands')


def evidence_qualified_trend(row):
    """Keep the original evidence contract available for immutable v3 replays."""
    return reproducible_observation(row) and len(verified_peers(row)) >= 2


def eligible_trend(row):
    # No minimum views/likes. Collection scope and motion evidence are independent.
    return collection_eligible(row) and evidence_qualified_trend(row)

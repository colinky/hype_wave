"""Conservative metadata checks for YouTube Music video-to-audio substitutions."""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache


OMV = "MUSIC_VIDEO_TYPE_OMV"
ATV = "MUSIC_VIDEO_TYPE_ATV"
UGC = "MUSIC_VIDEO_TYPE_UGC"
_LIVE = re.compile(r"\(live (?:from|at|in) [^()]+\)", re.I)
_GUEST = re.compile(r"\((?:with|feat\.?|ft\.?|featuring)\s+([^()]+)\)", re.I)
_OFFICIAL = re.compile(r"(.+?)\s+[-–—]\s+(.+?)\s+official\s+(?:m/?v|music video)", re.I)


@lru_cache(maxsize=4096)
def normalize_title(value: str) -> str:
    """Keep version, year and guest text in the default comparison."""
    value = unicodedata.normalize("NFKC", value).lower()
    value = re.sub(
        r"[^0-9a-z가-힣\u1100-\u11ff\u3130-\u318f\ua960-\ua97f\ud7b0-\ud7ff"
        r"\u3040-\u30ff\u4e00-\u9fff]+",
        " ",
        value,
    )
    return re.sub(r"\s+", " ", value).strip()


def _name(value):
    return normalize_title(value).replace(" ", "")


def _live_titles(title, author):
    # Collapse venue details, keeping the live marker on each localized title.
    text = _LIVE.sub(" (Live)", _GUEST.sub("", title))
    variants = set()
    names = {_name(name) for name in re.split(r"[()]", author) if _name(name)}
    for part in re.findall(r"(?:^|\()([^()]+?\s*\(Live\))", text, re.I):
        prefix, sep, song = part.partition(" - ")
        variants.add(normalize_title(song if sep and _name(prefix) in names else part))
    return variants


def title_candidate(video, audio, distributors):
    """A cheap shortlist shared by slot selection and publication verification."""
    title = video["normalized_title"]
    if not title:
        return ""
    if title == audio["normalized_title"]:
        return "exact"
    if audio["music_video_type"] != ATV:
        return ""
    if video["music_video_type"] == OMV:
        if title in _live_titles(audio["title"], audio["author"]):
            return "localized_live"
    if (video["music_video_type"] == UGC and video.get("channel_id")
            and distributors.get(video["channel_id"]) == video["author"]):
        match = _OFFICIAL.fullmatch(video["title"])
        if match and normalize_title(match[2]).endswith(" " + audio["normalized_title"]):
            return "distributor_mv"
    return ""


def live_credits_match(video, audio, title):
    """A bilingual topic channel must name the lead and credit every guest."""
    if len(audio["artist_ids"]) != 1:
        return False
    source = video["artist_names_by_id"]
    leads = set()
    for name in audio["artist_names_by_id"][audio["artist_ids"][0]]:
        bilingual = re.fullmatch(r"([^()]+)\s*\(([^()]+)\)", name)
        if bilingual:
            names = {_name(part) for part in bilingual.groups()}
            if len(names) == 2 and all(names):
                leads.update(k for k, variants in source.items() if names <= {_name(v) for v in variants})
    if len(leads) != 1:
        return False
    guests = set(source) - leads
    credits = {_name(c) for group in _GUEST.findall(title) for c in re.split(r",|&", group)}
    aliases = {k: {_name(part) for name in source[k] for part in name.split(" - ")} for k in guests}
    return (bool(guests) and all(credits & names for names in aliases.values())
            and credits <= set().union(*aliases.values()))


def distributor_credits_match(video, audio, official):
    """Verify the complete distributor heading against the audio and its official MV."""
    if (not official or official["music_video_type"] != OMV
            or official["artist_ids"] != audio["artist_ids"]
            or abs(official["length_seconds"] - video["length_seconds"]) > 2):
        return False
    ko, en = (normalize_title(audio["title_" + lang]) for lang in ("ko", "en"))
    if not ko or not en or ko == en or any(
        normalize_title(official["title_" + lang]) != title for lang, title in (("ko", ko), ("en", en))
    ):
        return False
    # A common release year may be printed just once after both translations.
    year = re.search(r" (?:19|20)\d{2}$", en)
    if year:
        ko = ko.removesuffix(year[0])
    match = _OFFICIAL.fullmatch(video["title"])
    if not match or normalize_title(match[2]) != f"{ko} {en}":
        return False
    credits = [_name(c) for c in match[1].split(",")]
    names = audio["artist_names_by_id"]
    if len(credits) != len(names):
        return False
    for variants in names.values():
        aliases = {_name(v) for v in variants} - {""}
        choices = aliases | {a + b for a in aliases for b in aliases if a != b}
        matching = [credit for credit in credits if credit in choices]
        if len(matching) != 1:
            return False
        credits.remove(matching[0])
    return not credits

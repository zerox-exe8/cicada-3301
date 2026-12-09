"""
Kyro Discord Bot - Music Query Normalization, Caching, and Candidate Scoring
Extracted from _extractor.py to isolate text normalization, playlist detection, and scoring heuristics.
"""

from __future__ import annotations

import difflib
import html
import logging
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from src.cogs.music._models import Track

logger = logging.getLogger("Kyro.Music.Extractor")

# Regex to reliably match and extract YouTube 11-char video ID from any link or text format
YOUTUBE_URL_REGEX = re.compile(
    r"(?:https?://)?(?:www\.|m\.|music\.)?(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|live/|embed/)|youtu\.be/)([a-zA-Z0-9_-]{11})",
    re.IGNORECASE,
)

# Conversational prefix and suffix pattern stripper (safe for titles like 'Play Date' or 'Suno Na')
CONVERSATIONAL_PREFIX_PATTERN = re.compile(
    r"^(?:(?:pls|please|can\s+you)\s+play\s+|(?:bhai\s+)?(?:ek\s+)?(?:gana|gaana|song)\s+(?:sunao|bajao|chalao|lagao)\s+|listen\s+to\s+|put\s+on\s+)",
    re.IGNORECASE,
)
CONVERSATIONAL_SUFFIX_PATTERN = re.compile(
    r"\s+(?:sunao|chalao|bajao|lagao|bhai)$",
    re.IGNORECASE,
)

METADATA_NOISE_PATTERN = re.compile(
    r"\b(?:official\s+(?:music\s+)?video|official\s+audio|lyric(?:al)?(?:\s+video)?|full\s+(?:video|song)|video\s+song|audio\s+song|hd\s+video|4k|1080p|320kbps|gaana\s+originals?|promo\s+video|visualizer)\b",
    re.IGNORECASE,
)

# Strip leading format prefixes (e.g. '8D Audio -', '[8D AUDIO]', '8D Song', 'Slowed + Reverb -')
AUDIO_FORMAT_PREFIX_PATTERN = re.compile(
    r"^(?:(?:\[|\()?\s*(?:8d|3d|16d|spatial|surround|lo-?fi|slowed(?:\s*\+\s*reverb)?|bass\s*boosted|remix|acoustic)?\s*(?:audio|music|songs?|version|mix)?\s*(?:\]|\))?\s*[-:|~•]\s*)+"
    r"|^(?:(?:\[|\()?\s*(?:8d|3d|16d|spatial|surround)\s*(?:audio|music|songs?|version|mix)?\s*(?:\]|\))?\s*[-:|~•]?\s*)+",
    re.IGNORECASE,
)

AUDIO_FORMAT_TAGS = re.compile(
    r"\b(?:use\s+headphones?|put\s+on\s+headphones?|headphones?\s+recommended|8d\s+audio|8d\s+song|8d\s+music|3d\s+audio|3d\s+song|spatial\s+audio)\b",
    re.IGNORECASE,
)

PHONETIC_TYPO_MAP = {
    "maan ki lagan": "mann ki lagan",
    "man ki lagan": "mann ki lagan",
    "fateh ali khan": "rahat fateh ali khan",
    "mossewala": "sidhu moose wala",
    "mosewala": "sidhu moose wala",
    "sidhu moosewala": "sidhu moose wala",
    "diljeet": "diljit dosanjh",
    "diljit dosanj": "diljit dosanjh",
    "arijith": "arijit singh",
    "arjit": "arijit singh",
    "arijit sing": "arijit singh",
    "aniruth": "anirudh",
    "alan waker": "alan walker",
    "marshmellow": "marshmello",
    "eminum": "eminem",
    "post malon": "post malone",
    "billie ellish": "billie eilish",
    "sabrina carptener": "sabrina carpenter",
    "karan ojla": "karan aujla",
    "ap dillon": "ap dhillon",
    "shub": "shubh",
    "badsha": "badshah",
    "honeysingh": "yo yo honey singh",
    "arman malik": "armaan malik",
    "atif": "atif aslam",
    "jubin": "jubin nautiyal",
}

# Modifiers indicating non-original / alternate versions of songs
UNWANTED_VERSION_KEYWORDS = [
    # DJ, Remixes & Dance edits
    "remix", "remixed", "dj", "dj mix", "dj version", "djs", "dance mix",
    "club mix", "flip", "bootleg", "drop", "bass boosted", "trap mix", "mashup",

    # Guitar, Instrumental & Acoustic Covers
    "guitar", "guitar cover", "fingerstyle", "lead guitar", "acoustic guitar",
    "acoustic", "unplugged", "piano version", "piano cover", "instrumental",
    "flute", "violin", "sitar", "harmonium", "ukulele", "orchestral", "8-bit",

    # Lo-fi, Slowed & Sped up
    "lofi", "lo-fi", "slowed", "slowed + reverb", "slowed down", "reverb",
    "chillhop", "nightcore", "daycore", "sped up", "speed up",

    # Covers & Non-original versions
    "cover", "reprise", "female version", "male version", "karaoke", "reply",
    "status", "ringtone", "dholki", "8d", "tribute", "parody",
    "originally performed", "originally by", "backing track", "backing",
    "amateur", "re-recorded", "tribute to", "bgm", "theme music",
    "rework", "re-work", "private school", "remake", "rendition", "adaptation",
    "sound tower", "cover version", "different version", "another version",
    "arz kiya", "spoof", "mimicry", "short version", "reaction",
]

# Recognized official music record labels and entertainment companies
OFFICIAL_MUSIC_LABELS = (
    "saregama", "t-series", "tseries", "sony music", "sonymusic", "zee music", "zeemusic",
    "yrf", "yash raj films", "tips official", "tips music", "tips industries", "speed records",
    "white hill", "geet mp3", "desi melodies", "aditya music", "lahari music", "eros now",
    "vevo", "warner music", "universal music", "atlantic records", "columbia records",
    "interscope", "def jam", "republic records", "times music", "venus", "shemaroo", "svf", "muzik247"
)

# Standard metadata tags indicating original studio or video releases
OFFICIAL_AUDIO_DESCRIPTORS = (
    "official audio", "official music video", "official video", "original track",
    "original song", "full video song", "lyric video", "lyrics video", "old hindi song"
)


def score_candidate(
    title: str,
    subtitle_or_author: str,
    query: str,
    views: int = 0,
    duration: int = 0,
    rank: int = 0,
    is_music_catalog: bool = False,
) -> float:
    """
    Score candidate song match to prioritize the original official version.
    Uses fuzzy token matching to handle transliteration variants (e.g. kesariya/kesariyaa).
    Supports delimited segmented title matching and search engine rank weighting.
    """
    c_title = (title or "").lower()
    c_author = (subtitle_or_author or "").lower()
    q_lower = query.lower().strip()
    q_words = set(re.findall(r"\w+", q_lower))

    user_requested = {
        kw for kw in UNWANTED_VERSION_KEYWORDS
        if kw in q_lower or any(part in q_words for part in kw.split())
    }

    score = 0.0
    q_tokens = [w for w in re.findall(r"\w+", q_lower) if len(w) > 1]
    title_tokens = [w for w in re.findall(r"\w+", c_title) if len(w) > 1]
    author_tokens = [w for w in re.findall(r"\w+", c_author) if len(w) > 1]

    def _fuzzy_match(tok: str, tokens: list) -> bool:
        """Check for exact, substring, or phonetic/edit-distance transliteration match."""
        if tok in tokens:
            return True
        for t in tokens:
            if (tok in t or t in tok) and abs(len(tok) - len(t)) <= 2:
                return True
            if len(tok) >= 3 and len(t) >= 3 and abs(len(tok) - len(t)) <= 2:
                if difflib.SequenceMatcher(None, tok, t).ratio() >= 0.70:
                    return True
        return False

    # Ensure the candidate has substantive overlap with the query
    substantive_q_tokens = [
        w for w in q_tokens
        if w not in {"8d", "3d", "audio", "song", "music", "video", "official", "use", "headphones", "sound", "track", "full", "hd", "4k"}
    ]
    title_matched_tokens = [tok for tok in substantive_q_tokens if _fuzzy_match(tok, title_tokens)]
    author_matched_tokens = [tok for tok in substantive_q_tokens if _fuzzy_match(tok, author_tokens)]
    missing_substantive = [tok for tok in substantive_q_tokens if tok not in title_matched_tokens and tok not in author_matched_tokens]

    if substantive_q_tokens and not title_matched_tokens and not author_matched_tokens:
        # Candidate has ZERO matching substantive words in either title OR artist: disqualify
        return -500.0

    matched = sum(1 for tok in q_tokens if _fuzzy_match(tok, title_tokens) or tok in c_author)
    if q_tokens:
        score += (matched / len(q_tokens)) * 60.0

    # Check for unwanted bracket keywords (e.g. '(Different Version)', '(Cover)', '(Acoustic)')
    bracket_content = " ".join(re.findall(r"[\(\[\{]([^\)\]\}]+)[\)\]\}]", c_title)).lower()
    has_unwanted_bracket = any(kw in bracket_content for kw in UNWANTED_VERSION_KEYWORDS if kw not in user_requested)

    clean_c_title = re.sub(r"\(.*?\)|\[.*?\]", "", c_title).strip()
    clean_c_title_low = clean_c_title.lower()
    clean_no_punct = re.sub(r"[\"']", "", clean_c_title_low).strip()
    q_clean = re.sub(r"[\"']", "", q_lower).strip()

    title_segments = [
        s.strip()
        for s in re.split(r"\s*[|•:/~]\s*|\s+[-–—]\s+", clean_no_punct)
        if s.strip()
    ]

    is_exact_title = bool(clean_no_punct and clean_no_punct == q_clean)
    is_exact_segment = any(seg == q_clean for seg in title_segments)
    is_fuzzy_segment = any(difflib.SequenceMatcher(None, seg, q_clean).ratio() >= 0.85 for seg in title_segments)
    is_primary_segment = bool(title_segments and (title_segments[0] == q_clean or title_segments[0].startswith(q_clean)))
    is_contained_title = bool(clean_no_punct and (clean_no_punct in q_clean or q_clean.startswith(clean_no_punct)))
    is_segment_contain = any((seg in q_clean or q_clean in seg) for seg in title_segments)

    # On curated music catalogs (e.g. YouTube Music), users often append movie/album names
    # (like "chaleya jawan") that don't appear in the clean track title/artist metadata.
    is_catalog_prefix_match = (
        is_music_catalog
        and bool(title_matched_tokens)
        and bool(clean_no_punct)
        and q_clean.startswith(clean_no_punct)
        and rank <= 1
    )

    if (is_exact_title or is_exact_segment) and not has_unwanted_bracket:
        score += 55.0
    elif (is_fuzzy_segment or is_primary_segment) and not has_unwanted_bracket:
        score += 45.0
    elif (is_contained_title or is_segment_contain) and not has_unwanted_bracket:
        # Only award title-containment bonus if the candidate author also matches query, there are no missing tokens,
        # or it's a curated catalog prefix match (e.g. "Chaleya" for "chaleya jawan").
        if not missing_substantive or bool(author_matched_tokens) or is_catalog_prefix_match:
            score += 35.0
        else:
            # Candidate title was just an isolated substring (e.g. artist name) and author didn't match
            score -= 80.0

    # Penalize if query had explicit substantive tokens completely missing from both candidate title and candidate author
    if missing_substantive:
        title_coverage = len(title_matched_tokens) / max(1, len(substantive_q_tokens))
        if title_coverage >= 0.70:
            score -= 25.0 * len(missing_substantive)
        elif is_catalog_prefix_match:
            score -= 20.0 * len(missing_substantive)
        elif not author_matched_tokens:
            score -= 150.0 * len(missing_substantive)
        else:
            score -= 60.0 * len(missing_substantive)

    # Ensure candidate core title has at least one substantive token present in query (prevents unrelated songs by same artist)
    core_words = [w for w in re.findall(r"\w{3,}", clean_c_title) if w not in {"from", "ost", "song", "audio", "video"}]
    query_substantive = [w for w in re.findall(r"\w{3,}", q_lower) if w not in {"from", "ost", "song", "audio", "video", "official"}]
    if core_words and query_substantive:
        is_artist_query = all(any(_fuzzy_match(qw, [at]) for at in author_tokens) for qw in query_substantive)
        overlap = [w for w in core_words if any(_fuzzy_match(w, [qw]) for qw in query_substantive)]
        if not overlap and not is_artist_query:
            score -= 100.0

    # Boost verified label releases, audio descriptors, and official artist topic tracks
    if any(label in c_title or label in c_author for label in OFFICIAL_MUSIC_LABELS):
        score += 30.0
    if any(desc in c_title or desc in c_author for desc in OFFICIAL_AUDIO_DESCRIPTORS):
        score += 25.0
    if " - topic" in c_author or "topic" in c_author:
        score += 40.0

    # Penalize unwanted modifier keywords using exact word boundaries
    # Avoid penalizing artist stage names containing "dj" (e.g. "DJ Snake", "DJ Khaled")
    for kw in UNWANTED_VERSION_KEYWORDS:
        if kw in user_requested or any(part in user_requested for part in kw.split()):
            continue

        pattern = rf"\b{re.escape(kw)}\b"
        in_title = bool(re.search(pattern, c_title))
        in_author = False if kw in ("dj", "djs") else bool(re.search(pattern, c_author))
        if in_title or in_author:
            # Heavily penalize unrequested alternate versions/covers/parodies so official songs win
            score -= 250.0
            break

    # Algorithmic search ranking bias (top YouTube search results carry view and authority momentum)
    if rank == 0:
        score += 35.0
    elif rank == 1:
        score += 20.0
    elif rank == 2:
        score += 10.0

    if views > 10_000_000:
        score += 40.0
    elif views > 1_000_000:
        score += 20.0

    # Standard song length is 120s - 600s; penalize short snippets (< 120s)
    if 120 <= duration <= 600:
        score += 15.0
    elif 0 < duration < 120:
        score -= 50.0
    elif duration > 1800:
        score -= 100.0

    return score


def pick_best_playable(
    candidates: List[Any],
    query_str: str,
    *,
    is_music_catalog: bool = True,
    max_candidates: int = 6,
) -> Optional[Any]:
    """Select the highest-scoring playable track, allowing soft curated-catalog matches while blocking unrelated/covers."""
    if not candidates:
        return None
    best_cand = None
    best_score = -999.0
    for idx, cand in enumerate(candidates[:max_candidates]):
        c_dur = int((getattr(cand, "length", 0) or 0) / 1000)
        sc = score_candidate(
            getattr(cand, "title", "") or "",
            getattr(cand, "author", "") or "",
            query_str,
            duration=c_dur,
            rank=idx,
            is_music_catalog=is_music_catalog,
        )
        if sc > best_score:
            best_score = sc
            best_cand = cand

    cutoff = -35.0 if is_music_catalog else 0.0
    if best_cand is not None and best_score > cutoff:
        return best_cand
    return None



# In-memory search cache with 10-minute TTL for instant repeat queries (capped at 1000 entries)
_SEARCH_CACHE: Dict[str, Tuple[float, Track]] = {}
_CACHE_TTL = 600.0  # 10 minutes
_MAX_SEARCH_CACHE_SIZE = 1000

# Fast cache for canonical search query resolutions (1 hour TTL, capped at 1000 entries)
_CANONICAL_CACHE: Dict[str, Tuple[float, str]] = {}
_CANONICAL_CACHE_TTL = 3600.0  # 1 hour
_MAX_CANONICAL_CACHE_SIZE = 1000


def _set_search_cache(key: str, value: Tuple[float, Track]) -> None:
    """Store in search cache with FIFO eviction at max capacity."""
    if len(_SEARCH_CACHE) >= _MAX_SEARCH_CACHE_SIZE:
        try:
            oldest = next(iter(_SEARCH_CACHE))
            del _SEARCH_CACHE[oldest]
        except (StopIteration, KeyError):
            logger.debug("Search cache FIFO eviction notice")
    _SEARCH_CACHE[key] = value


def _set_canonical_cache(key: str, value: Tuple[float, str]) -> None:
    """Store in canonical cache with FIFO eviction at max capacity."""
    if len(_CANONICAL_CACHE) >= _MAX_CANONICAL_CACHE_SIZE:
        try:
            oldest = next(iter(_CANONICAL_CACHE))
            del _CANONICAL_CACHE[oldest]
        except (StopIteration, KeyError):
            logger.debug("Canonical cache FIFO eviction notice")
    _CANONICAL_CACHE[key] = value


def normalize_unicode_text(text: str) -> str:
    r"""
    Normalize styled, mathematical, or script Unicode characters into standard plain letters,
    and strip emojis/variation selectors safely without erasing stylized alphanumeric words.
    """
    if not text:
        return ""
    # NFKD decomposes mathematical bold/italic/sans/serif/fullwidth and accented letters
    norm = unicodedata.normalize("NFKD", text)
    # Strip combining diacritical marks (e.g. Brahmāstra -> Brahmastra, Kesariyā -> Kesariya)
    norm = "".join(c for c in norm if not unicodedata.combining(c))
    # remove variation selectors & zero-width characters
    norm = re.sub(r"[\ufe00-\ufe0f\u200b-\u200d]", "", norm)
    # remove non-BMP characters (emojis and extra planes)
    norm = re.sub(r"[\U00010000-\U0010ffff]", " ", norm)
    # remove standard symbols (dingbats, misc symbols, enclosed characters)
    norm = re.sub(r"[\u2600-\u27bf\u2300-\u23ff\u2b50-\u2b55]", " ", norm)
    return norm


def clean_track_title(raw_title: str) -> str:
    """Clean raw track title for presentation."""
    if not raw_title:
        return ""
    clean = html.unescape(raw_title).strip()
    clean = normalize_unicode_text(clean)
    clean = AUDIO_FORMAT_PREFIX_PATTERN.sub("", clean).strip()
    clean = AUDIO_FORMAT_TAGS.sub("", clean).strip()
    clean = re.sub(r"\.mp3$", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"[\(\[\{][a-zA-Z0-9\-_]+\.(?:in|com|net|org|co|pk|cc)[\)\]\}]", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"[-–]\s*\d+\s*kbps.*$", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"\b\d+\s*kbps\b", "", clean, flags=re.IGNORECASE)
    clean = re.sub(
        r"[\(\[\{]\s*(?:official\s*(?:music\s*)?video|official\s+audio|music\s+video|lyrics?|lyric\s+video|full\s+song|hd|4k(?:\s*\d+\s*fps)?|1080p|audio|video|prod\..*?|dir\..*?|use\s+headphones?)[\)\]\}]",
        "",
        clean,
        flags=re.IGNORECASE,
    )
    clean = re.sub(r"^[\s\-:|~•]+|[\s\-:|~•]+$", "", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def parse_and_clean_query(raw_query: str) -> str:
    r"""
    Smart Universal Query Normalizer.
    Reads the full title without cutting or truncating:
    - Neutralizes symbols (| , / , \ , - , _ , ~ , • , : , () , [] , {}) to spaces
    - Strips non-music noise (viewing instructions, emojis, audio formats)
    - Retains full song name, primary artist, and featured artists intact
    """
    cleaned = html.unescape(raw_query).strip()
    cleaned = normalize_unicode_text(cleaned)

    # Strip conversational commands from start/end only
    cleaned = CONVERSATIONAL_PREFIX_PATTERN.sub("", cleaned)
    cleaned = CONVERSATIONAL_SUFFIX_PATTERN.sub("", cleaned)

    # Strip audio format prefixes (like '8D Audio -', '[8D AUDIO]', '8D Song')
    cleaned = AUDIO_FORMAT_PREFIX_PATTERN.sub("", cleaned).strip()
    cleaned = AUDIO_FORMAT_TAGS.sub("", cleaned).strip()
    cleaned = re.sub(r"[\(\[\{]\s*(?:8d|3d|16d|use\s+headphones?|slowed|reverb)[\)\]\}]", " ", cleaned, flags=re.IGNORECASE)

    # Normalize collaboration keywords like 'with', 'feat.', 'ft.'
    cleaned = re.sub(r"\b(?:with|feat\.?|ft\.?)\b", " ", cleaned, flags=re.IGNORECASE)

    # Convert all punctuation and delimiters (| , / , \ , - , _ , ~ , • , : , ; , () , [] , {}) to spaces
    # so NO symbol breaks the query and the full song title is read cleanly without confusion
    cleaned = re.sub(r"[|/\\_~•:;!@#$%^&*()\[\]{}<>+=?\"'`]", " ", cleaned)

    # Strip generic metadata noise (e.g. 'official video', '4k', 'full song', etc.)
    core = METADATA_NOISE_PATTERN.sub(" ", cleaned)
    core_lower = core.lower()

    # Apply phonetic typo corrections
    for typo, correction in PHONETIC_TYPO_MAP.items():
        if typo in core_lower:
            core = re.sub(rf"\b{re.escape(typo)}\b", correction, core, flags=re.IGNORECASE)

    # Clean leftover delimiters at edges
    core = re.sub(r"^[\s\-:|~•]+|[\s\-:|~•]+$", "", core)
    core = re.sub(r"\s+", " ", core).strip()
    return core if core else cleaned


def is_playlist_url(raw_url: str) -> bool:
    """Detect if a query/url is an external playlist or album link."""
    if not raw_url or not isinstance(raw_url, str):
        return False
    u = raw_url.strip()
    if u.startswith("<") and u.endswith(">"):
        u = u[1:-1].strip()
    u_low = u.lower()

    # YouTube: Match if URL has 'list=' or '/playlist'
    if any(yt in u_low for yt in ("youtube.com/", "youtu.be/", "music.youtube.com/")):
        m = re.search(r"[?&]list=([a-zA-Z0-9_-]+)", u_low)
        if m:
            list_id = m.group(1)
            # YouTube dynamic radio mix / uploader mix / endless radio: treat as single song if video id is present
            if list_id.startswith(("rd", "ul", "pu")) and ("v=" in u_low or "youtu.be/" in u_low):
                return False
            return True
        if "/playlist" in u_low:
            return True

    # Spotify Playlists & Albums (including intl-xx regional links)
    if any(sp in u_low for sp in ("spotify.com/", "spotify.link/", "spoti.fi/", "spotify.app.link/")):
        if any(sec in u_low for sec in ("/playlist/", "/album/")):
            return True

    # SoundCloud Sets
    if "soundcloud.com/" in u_low and "/sets/" in u_low:
        return True

    # Deezer & Apple Music Albums / Playlists
    if "deezer.com/" in u_low and any(seg in u_low for seg in ("/playlist/", "/album/")):
        return True
    if "music.apple.com/" in u_low and any(seg in u_low for seg in ("/playlist/", "/album/")):
        return True

    return False


SPOTIFY_SHORT_DOMAINS: tuple[str, ...] = ("spotify.link/", "spotify.app.link/", "spoti.fi/")
_SHORT_URL_CACHE: Dict[str, Tuple[float, str]] = {}
_SHORT_URL_CACHE_TTL = 600.0



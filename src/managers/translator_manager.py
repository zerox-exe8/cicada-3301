from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import urllib.parse
from collections import OrderedDict
from typing import TYPE_CHECKING, Any, Optional

import aiohttp

from src.database.postgres import PostgresDatabase

if TYPE_CHECKING:
    from src.core.cache import MicrosecondCache

logger = logging.getLogger("Kyro.Managers.Translator")

# Protect fenced code, inline code, Discord mentions, custom emojis, and URLs across translation engines.
_MASK_PATTERN = re.compile(
    r"(```[\s\S]*?```"
    r"|`[^`\n]+`"
    r"|<a?:[a-zA-Z0-9_]+:\d+>"
    r"|<@!?\d+>"
    r"|<@&\d+>"
    r"|<#\d+>"
    r"|https?://[^\s<>]+)"
)
_UNMASK_PATTERN = re.compile(r"\[\[\s*K(\d+)\s*\]\]")
_TOKEN_ONLY_PATTERN = re.compile(r"^(?:\[\[\s*K\d+\s*\]\]|\s)+$")
_NON_LATIN_SCRIPT_PATTERN = re.compile(
    r"[\u0900-\u097F\u0600-\u06FF\u0400-\u04FF\u3040-\u30FF\u4E00-\u9FFF\uAC00-\uD7AF\u0E00-\u0E7F]"
)
_COMMON_HINGLISH_HINTS = {
    "kya", "hai", "hain", "nhi", "nahi", "bhai", "yaar", "kaise", "kaisa", "kaisi",
    "kar", "karo", "karna", "kr", "hoga", "hogi", "tum", "tera", "teri", "mera",
    "meri", "mujhe", "tujhe", "hum", "aap", "bata", "btao", "batao", "samjha",
    "acha", "accha", "thik", "theek", "sahi", "galat", "abhi", "kal", "aaj",
    "kyu", "kyun", "kab", "kaha", "kahan", "kidhar", "kaun", "mat", "bhi",
    "koi", "kuch", "sab", "bahut", "bohot", "zyada", "thoda", "chahiye", "raha",
    "rha", "rhe", "rahe", "chal", "dekh", "sun", "bol", "lekin", "magar", "agar",
    "phir", "fir", "wale", "wala", "wali", "ye", "yeh", "wo", "woh", "iska",
    "uska", "apna", "khud", "baat", "kaam", "paisa", "dost", "mast", "op",
}

# Unicode regional indicator flag pairs to ISO language code mapping
FLAG_TO_LANG: dict[str, str] = {
    # Hindi / India
    "🇮🇳": "hi",
    # English
    "🇺🇸": "en",
    "🇬🇧": "en",
    "🇨🇦": "en",
    "🇦🇺": "en",
    # Spanish
    "🇪🇸": "es",
    "🇲🇽": "es",
    # French
    "🇫🇷": "fr",
    # German
    "🇩🇪": "de",
    # Japanese
    "🇯🇵": "ja",
    # Russian
    "🇷🇺": "ru",
    # Chinese
    "🇨🇳": "zh-CN",
    "🇹🇼": "zh-TW",
    # Arabic
    "🇦🇪": "ar",
    "🇸🇦": "ar",
    "🇪🇬": "ar",
    # Italian
    "🇮🇹": "it",
    # Portuguese
    "🇵🇹": "pt",
    "🇧🇷": "pt",
    # Korean
    "🇰🇷": "ko",
    # Turkish
    "🇹🇷": "tr",
    # Indonesian
    "🇮🇩": "id",
    # Dutch
    "🇳🇱": "nl",
    # Vietnamese
    "🇻🇳": "vi",
    # Thai
    "🇹🇭": "th",
    # Polish
    "🇵🇱": "pl",
    # Ukrainian
    "🇺🇦": "uk",
    # Swedish
    "🇸🇪": "sv",
}

LANGUAGE_NAMES: dict[str, str] = {
    "en": "English",
    "hi": "Hindi",
    "hinglish": "Hinglish",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "ja": "Japanese",
    "ko": "Korean",
    "zh-CN": "Chinese (Simplified)",
    "zh-TW": "Chinese (Traditional)",
    "ar": "Arabic",
    "ru": "Russian",
    "pt": "Portuguese",
    "it": "Italian",
    "tr": "Turkish",
    "id": "Indonesian",
    "nl": "Dutch",
    "vi": "Vietnamese",
    "th": "Thai",
    "pl": "Polish",
    "uk": "Ukrainian",
    "sv": "Swedish",
}

LANGUAGE_FLAGS: dict[str, str] = {
    "en": "🇺🇸",
    "hi": "🇮🇳",
    "hinglish": "🗣️",
    "es": "🇪🇸",
    "fr": "🇫🇷",
    "de": "🇩🇪",
    "ja": "🇯🇵",
    "ko": "🇰🇷",
    "zh-CN": "🇨🇳",
    "zh-TW": "🇹🇼",
    "ar": "🇸🇦",
    "ru": "🇷🇺",
    "pt": "🇧🇷",
    "it": "🇮🇹",
    "tr": "🇹🇷",
    "id": "🇮🇩",
    "nl": "🇳🇱",
    "vi": "🇻🇳",
    "th": "🇹🇭",
    "pl": "🇵🇱",
    "uk": "🇺🇦",
    "sv": "🇸🇪",
}

LANGUAGE_ALIASES: dict[str, str] = {
    "en": "en",
    "eng": "en",
    "english": "en",
    "hi": "hi",
    "hin": "hi",
    "hindi": "hi",
    "hl": "hinglish",
    "hinglish": "hinglish",
    "es": "es",
    "spa": "es",
    "spanish": "es",
    "espanol": "es",
    "fr": "fr",
    "fre": "fr",
    "french": "fr",
    "de": "de",
    "ger": "de",
    "german": "de",
    "ja": "ja",
    "jp": "ja",
    "jpn": "ja",
    "japanese": "ja",
    "ko": "ko",
    "kr": "ko",
    "kor": "ko",
    "korean": "ko",
    "zh": "zh-CN",
    "zh-cn": "zh-CN",
    "cn": "zh-CN",
    "chinese": "zh-CN",
    "zh-tw": "zh-TW",
    "tw": "zh-TW",
    "taiwan": "zh-TW",
    "ar": "ar",
    "ara": "ar",
    "arabic": "ar",
    "ru": "ru",
    "rus": "ru",
    "russian": "ru",
    "pt": "pt",
    "por": "pt",
    "br": "pt",
    "portuguese": "pt",
    "it": "it",
    "ita": "it",
    "italian": "it",
    "tr": "tr",
    "tur": "tr",
    "turkish": "tr",
    "id": "id",
    "ind": "id",
    "indonesian": "id",
    "nl": "nl",
    "dut": "nl",
    "dutch": "nl",
    "vi": "vi",
    "vie": "vi",
    "vietnamese": "vi",
    "th": "th",
    "tha": "th",
    "thai": "th",
    "pl": "pl",
    "pol": "pl",
    "polish": "pl",
    "uk": "uk",
    "ukr": "uk",
    "ukrainian": "uk",
    "sv": "sv",
    "swe": "sv",
    "swedish": "sv",
}


def resolve_language_code(raw: Optional[str]) -> Optional[str]:
    """Resolve user-supplied language alias or ISO code into a canonical supported code."""
    if not raw:
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    if cleaned in LANGUAGE_ALIASES:
        return LANGUAGE_ALIASES[cleaned]
    for code, name in LANGUAGE_NAMES.items():
        if cleaned == code.lower() or cleaned == name.lower():
            return code
    return None


def looks_like_hinglish(text: str) -> bool:
    """Heuristic check for Romanized Hindi/Hinglish words in Latin script text."""
    words = set(re.findall(r"[a-zA-Z]{2,}", text.lower()))
    if not words:
        return False
    hits = len(words & _COMMON_HINGLISH_HINTS)
    return hits >= 2 or (hits == 1 and len(words) <= 5)


def suggest_default_target(text: str, server_default: str = "en") -> str:
    """Choose a sensible initial target language when the user omits one."""
    base_default = resolve_language_code(server_default) or "en"
    if _NON_LATIN_SCRIPT_PATTERN.search(text) or looks_like_hinglish(text):
        return base_default if base_default != "hi" else "en"
    # Non-ASCII Latin accents (Spanish/French/German/etc.) generally warrant English default
    if any(ord(ch) > 127 for ch in text):
        return base_default
    return "hi" if base_default == "en" else base_default


def mask_discord_tokens(text: str) -> tuple[str, list[str]]:
    """Replace mentions, custom emojis, URLs, and code spans with safe placeholders."""
    tokens: list[str] = []

    def _repl(match: re.Match[str]) -> str:
        idx = len(tokens)
        tokens.append(match.group(0))
        return f"[[K{idx}]]"

    return _MASK_PATTERN.sub(_repl, text), tokens


def unmask_discord_tokens(text: str, tokens: list[str]) -> str:
    """Restore preserved Discord tokens back into translated text."""
    if not tokens:
        return text

    def _repl(match: re.Match[str]) -> str:
        idx = int(match.group(1))
        if 0 <= idx < len(tokens):
            return tokens[idx]
        return match.group(0)

    return _UNMASK_PATTERN.sub(_repl, text)


def chunk_text(text: str, max_len: int = 900) -> list[str]:
    """Split long text on paragraph/sentence/word boundaries to keep GET queries safe."""
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_len:
        window = remaining[:max_len]
        split_at = max(window.rfind("\n\n"), window.rfind("\n"), window.rfind(". "), window.rfind(" "))
        if split_at < max_len // 3:
            split_at = max_len
        chunk = remaining[:split_at].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:].strip()

    if remaining:
        chunks.append(remaining)
    return chunks


class TranslatorManager:
    """Manages translation engine, guild configuration, shared HTTP session, and LRU caching."""

    def __init__(self, db: PostgresDatabase, cache: Optional[MicrosecondCache] = None) -> None:
        self.db = db
        self.cache = cache
        # guild_id -> settings dict
        self._guild_settings: dict[int, dict[str, Any]] = {}
        # sha256(text:lang) -> (translated_text, detected_lang)
        self._translation_cache: OrderedDict[str, tuple[str, str]] = OrderedDict()
        # debounce tracking set: f"{message_id}:{user_id}:{lang}"
        self._recent_reactions: set[str] = set()
        self._lock = asyncio.Lock()
        self._http_session: Optional[aiohttp.ClientSession] = None

    async def _get_http_session(self) -> aiohttp.ClientSession:
        """Lazily initialize and reuse a shared aiohttp session for fast translations."""
        if self._http_session is None or self._http_session.closed:
            self._http_session = aiohttp.ClientSession()
        return self._http_session

    async def close(self) -> None:
        """Close the persistent translator HTTP session cleanly on shutdown."""
        if self._http_session and not self._http_session.closed:
            await self._http_session.close()
            self._http_session = None

    async def load_cache(self) -> None:
        """Load guild translator settings from database."""
        try:
            rows = await self.db.fetch_all("SELECT * FROM guild_translator_settings;")
            async with self._lock:
                self._guild_settings.clear()
                for r in rows:
                    gid = int(r["guild_id"])
                    disabled = [int(c) for c in (r.get("disabled_channels") or [])]
                    default_lang = resolve_language_code(r.get("default_lang")) or "en"
                    self._guild_settings[gid] = {
                        "is_enabled": bool(r.get("is_enabled", True)),
                        "reaction_enabled": bool(r.get("reaction_enabled", True)),
                        "target_mode": str(r.get("target_mode") or "public"),
                        "default_lang": default_lang,
                        "disabled_channels": set(disabled),
                    }
            logger.info(f"Loaded {len(self._guild_settings)} guild translator configuration(s).")
        except Exception as e:
            logger.error(f"Failed to load translator cache: {e}", exc_info=e)

    def get_settings(self, guild_id: int) -> dict[str, Any]:
        """Get guild translator configuration with sensible defaults."""
        return self._guild_settings.get(
            guild_id,
            {
                "is_enabled": True,
                "reaction_enabled": True,
                "target_mode": "ephemeral",
                "default_lang": "en",
                "disabled_channels": set(),
            },
        )

    def is_translator_allowed(self, guild_id: Optional[int], channel_id: Optional[int]) -> bool:
        """Verify if interactive/command translation is enabled for the guild and channel."""
        if not guild_id:
            return True
        conf = self.get_settings(guild_id)
        if not conf["is_enabled"]:
            return False
        if channel_id and channel_id in conf["disabled_channels"]:
            return False
        return True

    def is_channel_enabled(self, guild_id: int, channel_id: int) -> bool:
        """Verify if flag-reaction translation features are allowed in the specified channel."""
        conf = self.get_settings(guild_id)
        if not conf["is_enabled"] or not conf["reaction_enabled"]:
            return False
        return channel_id not in conf["disabled_channels"]

    async def update_settings(
        self,
        guild_id: int,
        is_enabled: Optional[bool] = None,
        reaction_enabled: Optional[bool] = None,
        target_mode: Optional[str] = None,
        disabled_channels: Optional[set[int]] = None,
        default_lang: Optional[str] = None,
    ) -> None:
        """Update guild translation settings."""
        curr = self.get_settings(guild_id)
        new_enabled = is_enabled if is_enabled is not None else curr["is_enabled"]
        new_reaction = reaction_enabled if reaction_enabled is not None else curr["reaction_enabled"]
        new_mode = target_mode if target_mode is not None else curr["target_mode"]
        new_default_lang = resolve_language_code(default_lang) if default_lang else curr.get("default_lang", "en")
        if not new_default_lang:
            new_default_lang = curr.get("default_lang", "en")
        new_disabled = list(disabled_channels) if disabled_channels is not None else list(curr["disabled_channels"])

        query = """
        INSERT INTO guild_translator_settings (guild_id, is_enabled, reaction_enabled, target_mode, default_lang, disabled_channels)
        VALUES ($1, $2, $3, $4, $5, $6)
        ON CONFLICT (guild_id) DO UPDATE SET
            is_enabled = EXCLUDED.is_enabled,
            reaction_enabled = EXCLUDED.reaction_enabled,
            target_mode = EXCLUDED.target_mode,
            default_lang = EXCLUDED.default_lang,
            disabled_channels = EXCLUDED.disabled_channels,
            updated_at = CURRENT_TIMESTAMP;
        """
        await self.db.execute(query, guild_id, new_enabled, new_reaction, new_mode, new_default_lang, new_disabled)

        async with self._lock:
            self._guild_settings[guild_id] = {
                "is_enabled": new_enabled,
                "reaction_enabled": new_reaction,
                "target_mode": new_mode,
                "default_lang": new_default_lang,
                "disabled_channels": set(new_disabled),
            }

    async def toggle_disabled_channel(self, guild_id: int, channel_id: int) -> bool:
        """Toggle a channel in the guild's disabled list. Returns True if now disabled."""
        curr = self.get_settings(guild_id)
        disabled = set(curr["disabled_channels"])
        if channel_id in disabled:
            disabled.remove(channel_id)
            is_now_disabled = False
        else:
            disabled.add(channel_id)
            is_now_disabled = True
        await self.update_settings(guild_id, disabled_channels=disabled)
        return is_now_disabled

    def is_debounce_active(self, message_id: int, user_id: int, target_lang: str) -> bool:
        """Prevent reaction spam for the same user, message, and target language."""
        key = f"{message_id}:{user_id}:{target_lang}"
        if key in self._recent_reactions:
            return True
        self._recent_reactions.add(key)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = asyncio.get_event_loop()
        loop.call_later(10.0, self._recent_reactions.discard, key)
        return False

    async def _translate_gtx_chunk(
        self,
        chunk: str,
        target_lang: str,
        session: aiohttp.ClientSession,
    ) -> tuple[str, str]:
        """Translate a single safe-length chunk via Google GTX endpoint."""
        encoded_query = urllib.parse.quote(chunk)
        encoded_target = urllib.parse.quote(target_lang, safe="")
        url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl={encoded_target}&dt=t&q={encoded_query}"
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Kyro-Translator/2.0"}

        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=5.0)) as resp:
            if resp.status != 200:
                return ("", "unknown")
            data = await resp.json()
            translated_chunks = []
            detected_lang = "auto"
            if isinstance(data, list) and len(data) > 0 and isinstance(data[0], list):
                for seg in data[0]:
                    if isinstance(seg, list) and len(seg) > 0 and seg[0]:
                        translated_chunks.append(str(seg[0]))
            if len(data) > 2 and isinstance(data[2], str):
                detected_lang = data[2]
            return ("".join(translated_chunks).strip(), detected_lang)

    async def _translate_with_gtx(
        self,
        masked_text: str,
        target_lang: str,
        session: aiohttp.ClientSession,
    ) -> Optional[tuple[str, str]]:
        """Translate masked text (with chunking) via Google GTX."""
        try:
            pieces = chunk_text(masked_text, max_len=900)
            out_parts: list[str] = []
            detected = "auto"
            for piece in pieces:
                part, det = await self._translate_gtx_chunk(piece, target_lang, session)
                if not part:
                    return None
                out_parts.append(part)
                if detected == "auto" and det not in ("auto", "unknown"):
                    detected = det
            combined = "\n".join(out_parts) if len(pieces) > 1 and "\n" in masked_text else " ".join(out_parts)
            return (combined.strip(), detected)
        except Exception as e:
            logger.debug(f"Notice during Google GTX translation: {e}")
            return None

    async def _translate_with_gemini(
        self,
        masked_text: str,
        target_lang: str,
        session: aiohttp.ClientSession,
    ) -> Optional[tuple[str, str]]:
        """Translate via Gemini Flash Lite (used for Hinglish & smart fallback)."""
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            return None

        target_name = LANGUAGE_NAMES.get(target_lang, target_lang)
        extra_rule = (
            "Write natural conversational Hinglish using Roman/Latin script (e.g. 'Bhai kya haal hai?'). "
            if target_lang == "hinglish"
            else "Understand Romanized Hindi/Hinglish slang accurately if present. "
        )
        prompt = (
            f"Translate the following message into natural, fluent {target_name}. "
            f"{extra_rule}"
            f"Keep placeholders like [[K0]], [[K1]] exact and untouched. Preserve emojis and tone. "
            f'Respond strictly in valid JSON matching: {{"translated": "string", "detected": "iso_code"}}\n\n'
            f"Message:\n{masked_text[:2000]}"
        )
        headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
        }
        try:
            async with session.post(
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-lite-latest:generateContent",
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=6.0),
            ) as g_resp:
                if g_resp.status != 200:
                    return None
                g_data = await g_resp.json()
                candidates = g_data.get("candidates") or []
                if not candidates:
                    return None
                parts = candidates[0].get("content", {}).get("parts", [])
                if not parts:
                    return None
                raw_text = str(parts[0].get("text", "{}")).strip()
                if raw_text.startswith("```"):
                    raw_text = raw_text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict) and parsed.get("translated"):
                    return (str(parsed["translated"]).strip(), str(parsed.get("detected", "auto")))
        except Exception as e:
            logger.debug(f"Notice during Gemini translation: {e}")
        return None

    async def translate(
        self,
        text: str,
        target_lang: str,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> tuple[str, str]:
        """
        Translate input text into target language code.
        Returns: (translated_text, detected_source_language)
        """
        clean_text = text.strip()
        if not clean_text:
            return ("", "unknown")

        resolved_target = resolve_language_code(target_lang) or target_lang
        cache_key = hashlib.sha256(f"{clean_text}:{resolved_target}".encode("utf-8")).hexdigest()

        if cache_key in self._translation_cache:
            self._translation_cache.move_to_end(cache_key)
            return self._translation_cache[cache_key]

        if self.cache and getattr(self.cache, "is_distributed_enabled", False):
            l2_hit = await self.cache.l2_get(f"tl:{cache_key}")
            if isinstance(l2_hit, (list, tuple)) and len(l2_hit) == 2:
                res = (str(l2_hit[0]), str(l2_hit[1]))
                self._set_cache(cache_key, res)
                return res

        masked_text, tokens = mask_discord_tokens(clean_text)
        if _TOKEN_ONLY_PATTERN.match(masked_text):
            return (clean_text, "unknown")

        http_session = session if session is not None else await self._get_http_session()
        result: Optional[tuple[str, str]] = None

        if resolved_target == "hinglish":
            result = await self._translate_with_gemini(masked_text, "hinglish", http_session)
            if not result:
                # Graceful fallback to Hindi if Gemini key is unavailable
                result = await self._translate_with_gtx(masked_text, "hi", http_session)
        else:
            result = await self._translate_with_gtx(masked_text, resolved_target, http_session)
            # If GTX misclassified Romanized Hinglish as English and returned unchanged text, escalate to Gemini
            if (
                result
                and result[0].lower() == masked_text.lower()
                and looks_like_hinglish(masked_text)
                and resolved_target != "hinglish"
            ):
                gem_retry = await self._translate_with_gemini(masked_text, resolved_target, http_session)
                if gem_retry and gem_retry[0]:
                    result = gem_retry
            elif not result:
                result = await self._translate_with_gemini(masked_text, resolved_target, http_session)

        if result and result[0]:
            restored = unmask_discord_tokens(result[0], tokens)
            final_res = (restored, result[1])
            self._set_cache(cache_key, final_res)
            if self.cache and getattr(self.cache, "is_distributed_enabled", False):
                await self.cache.l2_set(f"tl:{cache_key}", [restored, result[1]], ttl_seconds=3600)
            return final_res

        return (clean_text, "unknown")

    def _set_cache(self, key: str, value: tuple[str, str], max_size: int = 2000) -> None:
        """Store translation in L1 LRU cache with eviction when max capacity is reached."""
        if key in self._translation_cache:
            self._translation_cache.move_to_end(key)
        self._translation_cache[key] = value
        while len(self._translation_cache) > max_size:
            self._translation_cache.popitem(last=False)

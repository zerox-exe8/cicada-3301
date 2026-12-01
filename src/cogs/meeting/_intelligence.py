from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any, Callable, Optional

import aiohttp

logger = logging.getLogger("Kyro.Meeting.Intelligence")

GEMINI_INTELLIGENCE_MODELS: tuple[str, ...] = (
    "gemini-flash-latest",
    "gemma-4-26b-a4b-it",
    "gemini-flash-lite-latest",
)
GEMINI_AUDIO_MODELS: tuple[str, ...] = (
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
)
GROQ_INTELLIGENCE_MODELS: tuple[str, ...] = (
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
    "gemma2-9b-it",
)

MEETING_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "summary": {"type": "STRING"},
        "decisions": {"type": "STRING"},
        "action_items": {"type": "STRING"},
        "topics": {"type": "STRING"},
    },
    "required": ["summary", "decisions", "action_items", "topics"],
}

_MAP_CHUNK_CHAR_LIMIT = 12000
_MAP_CHUNK_OVERLAP_LINES = 4
_MAP_REDUCE_THRESHOLD = 28000
_MAX_MAP_CHUNKS = 10


def smart_truncate(text: str, max_chars: int = 3800, suffix: str = "...") -> str:
    """Truncate text at paragraph, sentence, or word boundaries, strictly <= max_chars."""
    if not text:
        return ""
    cleaned = text.strip()
    if max_chars <= 0:
        return ""
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= len(suffix):
        return cleaned[:max_chars]

    budget = max_chars - len(suffix)

    para_idx = cleaned.rfind("\n\n", int(budget * 0.55), budget + 1)
    if para_idx != -1:
        return cleaned[:para_idx].rstrip() + suffix

    best_sent = -1
    for punct in (".\n", ".\n\n", "! ", "? ", ". "):
        idx = cleaned.rfind(punct, int(budget * 0.5), budget + 1)
        if idx != -1:
            end_pos = idx + (1 if punct.endswith(" ") else len(punct.strip()))
            if end_pos <= budget and end_pos > best_sent:
                best_sent = end_pos
    if best_sent != -1:
        return cleaned[:best_sent].rstrip() + suffix

    space_idx = cleaned.rfind(" ", int(budget * 0.7), budget + 1)
    if space_idx != -1:
        return cleaned[:space_idx].rstrip() + suffix

    return cleaned[:budget].rstrip() + suffix


def _allocate_section_budgets(lengths: dict[str, int], weights: dict[str, float], total_budget: int) -> dict[str, int]:
    """Distribute a shared character budget across enabled sections without wasting slack."""
    if not lengths:
        return {}
    if sum(lengths.values()) <= total_budget:
        return dict(lengths)

    budgets: dict[str, int] = {}
    remaining = total_budget
    pending = dict(lengths)

    while pending:
        weight_sum = sum(weights.get(k, 1.0) for k in pending) or float(len(pending))
        allocated_under_cap = False
        for key in list(pending.keys()):
            share = max(120, int(remaining * (weights.get(key, 1.0) / weight_sum)))
            if pending[key] <= share:
                budgets[key] = pending.pop(key)
                remaining = max(0, remaining - budgets[key])
                allocated_under_cap = True
        if not allocated_under_cap:
            weight_sum = sum(weights.get(k, 1.0) for k in pending) or float(len(pending))
            for idx, key in enumerate(pending.keys()):
                if idx == len(pending) - 1:
                    budgets[key] = max(80, remaining)
                else:
                    share = max(80, int(remaining * (weights.get(key, 1.0) / weight_sum)))
                    budgets[key] = share
                    remaining = max(0, remaining - share)
            break

    return budgets


def fit_meeting_card_sections(
    summary: str,
    decisions: str,
    action_items: str,
    enabled_modules: set[str],
    fixed_overhead: int = 520,
    total_limit: int = 3900,
) -> dict[str, str]:
    """Fit all enabled Components V2 card sections cleanly within Discord's 4,000-char limit."""
    raw_sections: dict[str, str] = {}
    if "summary" in enabled_modules:
        raw_sections["summary"] = (summary or "").strip()
    if "decisions" in enabled_modules:
        raw_sections["decisions"] = (decisions or "").strip()
    if "action_items" in enabled_modules:
        raw_sections["action_items"] = (action_items or "").strip()

    if not raw_sections:
        return {"summary": "", "decisions": "", "action_items": ""}

    # Reserve ~6 chars per paragraph for the leading arrow prefix added by the card builder.
    para_count = max(1, raw_sections.get("summary", "").count("\n\n") + 1)
    available = max(600, total_limit - fixed_overhead - (para_count * 6))
    lengths = {k: len(v) for k, v in raw_sections.items()}
    weights = {"summary": 0.56, "decisions": 0.22, "action_items": 0.22}
    budgets = _allocate_section_budgets(lengths, weights, available)

    return {
        "summary": smart_truncate(raw_sections["summary"], budgets["summary"]) if "summary" in raw_sections else "",
        "decisions": smart_truncate(raw_sections["decisions"], budgets["decisions"]) if "decisions" in raw_sections else "",
        "action_items": smart_truncate(raw_sections["action_items"], budgets["action_items"]) if "action_items" in raw_sections else "",
    }


def clean_and_coalesce_timeline(
    timeline: list[tuple[float, str, str]],
    is_phantom_fn: Callable[[str], bool],
    merge_fn: Callable[[str, str], str],
    coalesce_gap_seconds: float = 4.5,
) -> list[tuple[float, str, str]]:
    """Sort transcript events chronologically, drop phantom ASR noise, and merge adjacent same-speaker turns."""
    sorted_items = sorted(timeline, key=lambda item: item[0])
    filtered: list[tuple[float, str, str]] = []
    for t_stamp, speaker, text in sorted_items:
        clean = (text or "").strip()
        if clean and not is_phantom_fn(clean):
            filtered.append((max(0.0, float(t_stamp)), speaker, clean))

    coalesced: list[tuple[float, str, str]] = []
    for t_stamp, speaker, text in filtered:
        if coalesced and coalesced[-1][1] == speaker and (t_stamp - coalesced[-1][0]) <= coalesce_gap_seconds:
            prev_t, prev_speaker, prev_text = coalesced[-1]
            coalesced[-1] = (prev_t, prev_speaker, merge_fn(prev_text, text))
        else:
            coalesced.append((t_stamp, speaker, text))
    return coalesced


def build_speaker_transcripts(coalesced_timeline: list[tuple[float, str, str]]) -> list[tuple[str, str]]:
    """Aggregate ordered speaker transcripts from an already-cleaned chronological timeline."""
    grouped: dict[str, list[str]] = {}
    for _, speaker, text in coalesced_timeline:
        if text.strip():
            grouped.setdefault(speaker, []).append(text.strip())
    return [(speaker, " ".join(parts).strip()) for speaker, parts in grouped.items() if parts]


def format_chronological_transcript(coalesced_timeline: list[tuple[float, str, str]]) -> str:
    """Format coalesced timeline entries into [MM:SS] or [HH:MM:SS] dialogue lines."""
    lines: list[str] = []
    use_hours = bool(coalesced_timeline and coalesced_timeline[-1][0] >= 3600)
    for t_stamp, speaker, text in coalesced_timeline:
        total_secs = max(0, int(t_stamp))
        if use_hours:
            hrs, rem = divmod(total_secs, 3600)
            mins, secs = divmod(rem, 60)
            ts_str = f"{hrs:02d}:{mins:02d}:{secs:02d}"
        else:
            mins, secs = divmod(total_secs, 60)
            ts_str = f"{mins:02d}:{secs:02d}"
        lines.append(f"[{ts_str}] {speaker}: {text}")
    return "\n".join(lines)


def split_transcript_chunks(
    transcript: str,
    chunk_char_limit: int = _MAP_CHUNK_CHAR_LIMIT,
    overlap_lines: int = _MAP_CHUNK_OVERLAP_LINES,
) -> list[str]:
    """Split a long transcript along line boundaries with small line overlap to preserve context."""
    lines = [ln for ln in transcript.splitlines() if ln.strip()]
    if not lines:
        return []

    chunks: list[str] = []
    idx = 0
    while idx < len(lines):
        current: list[str] = []
        char_count = 0
        start_idx = idx
        while idx < len(lines):
            line = lines[idx]
            projected = char_count + len(line) + 1
            if current and projected > chunk_char_limit:
                break
            current.append(line)
            char_count = projected
            idx += 1
        chunks.append("\n".join(current))
        if idx >= len(lines):
            break
        # Step back slightly for cross-chunk context while guaranteeing forward progress
        next_idx = max(start_idx + 1, idx - overlap_lines)
        idx = next_idx
        if len(chunks) >= _MAX_MAP_CHUNKS:
            chunks[-1] = "\n".join(lines[start_idx:])
            break
    return chunks


def _extract_json_object(raw_text: str) -> Optional[dict[str, Any]]:
    """Parse JSON from raw LLM output, tolerating markdown code fences or leading/trailing prose."""
    raw = (raw_text or "").strip()
    if not raw:
        return None
    if "```" in raw:
        fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", raw, flags=re.DOTALL)
        if fence_match:
            raw = fence_match.group(1).strip()

    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        first_brace = raw.find("{")
        last_brace = raw.rfind("}")
        if first_brace != -1 and last_brace > first_brace:
            try:
                parsed = json.loads(raw[first_brace : last_brace + 1])
                return parsed if isinstance(parsed, dict) else None
            except json.JSONDecodeError:
                return None
    return None


def _normalize_intel_field(val: Any, default: str) -> str:
    """Normalize string or list/dict LLM JSON values into clean Discord markdown bullets/prose."""
    if isinstance(val, list):
        items: list[str] = []
        for item in val:
            if isinstance(item, dict):
                person = item.get("person") or item.get("name") or item.get("member") or item.get("owner") or ""
                task = item.get("task") or item.get("action") or item.get("decision") or item.get("description") or str(item)
                priority = item.get("priority", "")
                prio_str = f" [{priority}]" if priority else ""
                items.append(f"• @{person}: {task}{prio_str}" if person else f"• {task}{prio_str}")
            elif str(item).strip():
                clean = str(item).strip().lstrip("•- ").strip()
                items.append(f"• {clean}")
        return "\n".join(items) if items else default
    if isinstance(val, str) and val.strip():
        return val.strip()
    return default


def parse_and_normalize_intel(raw_json_str: str) -> Optional[dict[str, str]]:
    """Parse and validate meeting intelligence JSON; reject empty payloads."""
    parsed = _extract_json_object(raw_json_str)
    if not parsed:
        return None

    summary = _normalize_intel_field(parsed.get("summary"), "")
    if not summary or len(summary) < 10:
        return None

    return {
        "summary": summary,
        "decisions": _normalize_intel_field(parsed.get("decisions"), "• No explicit decisions recorded."),
        "action_items": _normalize_intel_field(parsed.get("action_items"), "• No formal tasks assigned."),
        "topics": _normalize_intel_field(parsed.get("topics"), "General Discussion"),
    }


def build_extractive_fallback(
    full_transcript: str,
    all_speakers: list[str] | None = None,
    reason: str = "",
) -> dict[str, str]:
    """Produce a grounded extractive summary from real dialogue lines if all LLM providers fail."""
    lines = [ln.strip() for ln in (full_transcript or "").splitlines() if ln.strip() and not ln.strip().startswith("===")]
    speakers_str = ", ".join(s for s in (all_speakers or []) if s.strip()) or "Participants"

    if not lines:
        return {
            "summary": "Meeting concluded without substantive discussion.",
            "decisions": "• No major decisions recorded.",
            "action_items": "• No pending action items.",
            "topics": "General VC",
        }

    # Select representative lines from opening, middle, and closing without fabricating anything
    sample_indices: list[int] = []
    if len(lines) <= 6:
        sample_indices = list(range(len(lines)))
    else:
        sample_indices = [0, 1, len(lines) // 2, len(lines) // 2 + 1, len(lines) - 2, len(lines) - 1]
    seen: set[int] = set()
    excerpts = [lines[i] for i in sample_indices if i not in seen and not seen.add(i)]  # type: ignore[func-returns-value]
    excerpt_block = "\n".join(f"- {smart_truncate(ln, 180)}" for ln in excerpts)
    note_suffix = f" ({reason})" if reason else ""

    return {
        "summary": (
            f"AI summary service temporarily unavailable{note_suffix}. "
            f"Recorded dialogue from {speakers_str} ({len(lines)} turns captured).\n\n"
            f"Key transcript excerpts:\n{excerpt_block}"
        ),
        "decisions": "• Review the attached full verbatim transcript for confirmed decisions.",
        "action_items": "• Review the attached full verbatim transcript for assigned tasks.",
        "topics": "Recorded Voice Session",
    }


async def _call_gemini_text(
    session: aiohttp.ClientSession,
    api_key: str,
    prompt: str,
    models: tuple[str, ...],
    *,
    json_mode: bool = True,
    temperature: float = 0.25,
    timeout_seconds: float = 45.0,
) -> tuple[Optional[str], str]:
    """Try Gemini/Gemma models in order; return (response_text, last_error)."""
    headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
    last_err = ""

    for model in models:
        gen_cfg: dict[str, Any] = {"temperature": temperature}
        if json_mode and model.startswith("gemini"):
            gen_cfg["responseMimeType"] = "application/json"
            gen_cfg["responseSchema"] = MEETING_RESPONSE_SCHEMA
        elif json_mode:
            gen_cfg["responseMimeType"] = "application/json"

        payload = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": gen_cfg}
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

        try:
            async with session.post(
                url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout_seconds)
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    candidates = data.get("candidates") or []
                    parts = candidates[0].get("content", {}).get("parts") or [] if candidates else []
                    text = parts[0].get("text", "").strip() if parts else ""
                    if text:
                        return text, ""
                    last_err = f"{model}: empty candidates"
                else:
                    err_body = (await resp.text())[:160]
                    last_err = f"{model}: HTTP {resp.status}"
                    logger.warning(f"Gemini intelligence ({model}) returned HTTP {resp.status}: {err_body}")
        except Exception as e:
            last_err = f"{model}: {type(e).__name__}"
            logger.debug(f"Gemini intelligence ({model}) exception: {e}")

    return None, last_err


async def _call_groq_text(
    session: aiohttp.ClientSession,
    api_key: str,
    prompt: str,
    models: tuple[str, ...] = GROQ_INTELLIGENCE_MODELS,
    *,
    json_mode: bool = True,
    temperature: float = 0.25,
    timeout_seconds: float = 35.0,
) -> tuple[Optional[str], str]:
    """Try Groq chat completion models in order; return (response_text, last_error)."""
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "KyroMeetingAssistant/1.0",
    }
    sys_msg = (
        "You are a professional meeting intelligence engine. Output strictly valid JSON matching keys: summary, decisions, action_items, topics."
        if json_mode
        else "You are a professional meeting intelligence analyst. Output concise, factual notes grounded strictly in the transcript."
    )
    last_err = ""

    for model in models:
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": prompt},
            ],
            "temperature": temperature,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        try:
            async with session.post(
                "https://api.groq.com/openai/v1/chat/completions",
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout_seconds),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    choices = data.get("choices") or []
                    content = choices[0].get("message", {}).get("content", "").strip() if choices else ""
                    if content:
                        return content, ""
                    last_err = f"{model}: empty choices"
                else:
                    err_body = (await resp.text())[:160]
                    last_err = f"{model}: HTTP {resp.status}"
                    logger.warning(f"Groq intelligence ({model}) returned HTTP {resp.status}: {err_body}")
        except Exception as e:
            last_err = f"{model}: {type(e).__name__}"
            logger.debug(f"Groq intelligence ({model}) exception: {e}")

    return None, last_err


async def _map_extract_chunk(
    session: aiohttp.ClientSession,
    sem: asyncio.Semaphore,
    chunk_idx: int,
    chunk_text: str,
    gemini_key: str,
    groq_key: str,
) -> str:
    """Stage-1 Map step: normalize Hinglish ASR noise and extract factual bullet points for one chunk."""
    map_prompt = (
        f"You are analyzing segment #{chunk_idx + 1} of a Discord voice meeting transcript (Hindi/Hinglish/English).\n"
        "Tasks:\n"
        "1. Mentally clean obvious ASR spelling typos while staying 100% faithful to what speakers actually said.\n"
        "2. List all substantive discussion points, opinions by speaker name, proposals, explicit decisions, and assigned tasks with their [MM:SS] timestamps.\n"
        "3. Do NOT invent facts or merge different speakers' opinions.\n"
        "Output concise, dense factual bullet points in natural Hinglish/English.\n\n"
        f"Transcript Segment:\n{chunk_text}"
    )
    async with sem:
        text: Optional[str] = None
        if gemini_key:
            text, _ = await _call_gemini_text(
                session,
                gemini_key,
                map_prompt,
                models=("gemini-flash-lite-latest", "gemma-4-26b-a4b-it", "gemini-flash-latest"),
                json_mode=False,
                temperature=0.2,
                timeout_seconds=25.0,
            )
        if not text and groq_key:
            text, _ = await _call_groq_text(
                session,
                groq_key,
                map_prompt,
                models=("llama-3.1-8b-instant", "llama-3.3-70b-versatile"),
                json_mode=False,
                temperature=0.2,
                timeout_seconds=25.0,
            )
        if text:
            return f"--- Segment {chunk_idx + 1} Notes ---\n{text.strip()}"
        return f"--- Segment {chunk_idx + 1} Excerpt ---\n{smart_truncate(chunk_text, 2500)}"


def _build_synthesis_prompt(
    feed_transcript: str,
    duration_seconds: int,
    host_display: str,
    speakers_str: str,
    lines_count: int,
) -> str:
    """Build the grounded Stage-2 executive synthesis prompt."""
    duration_minutes = max(1, duration_seconds // 60)
    if duration_seconds < 180 or lines_count < 8:
        depth_instruction = (
            "- Provide a crisp, cohesive 2-paragraph Executive Summary in natural Romanized Hinglish/English.\n"
            f"- Explain how {host_display} initiated the discussion, exact topics raised, and what each speaker contributed.\n"
            "- Capture every real agreement and task without padding or fabricating details."
        )
    elif duration_seconds >= 900:
        depth_instruction = (
            f"- This was an extensive {duration_minutes}-minute meeting.\n"
            "- Provide a rich, structured 3-to-4 paragraph Executive Narrative covering context, core debates, individual viewpoints of EVERY speaker, and final outcomes.\n"
            f"- Highlight {host_display}'s framing alongside each participant's proposals and concerns.\n"
            "- Detail decisions with rationale (WHAT, WHY, WHO supported) and action items with @Member ownership."
        )
    else:
        depth_instruction = (
            "- Provide a thorough, cohesive 3-paragraph Executive Summary explaining the context, key discussions, and outcomes.\n"
            f"- Attribute points accurately across ALL participants (including {host_display}).\n"
            "- List grounded decisions with rationale and clear action items with assigned owners."
        )

    return (
        "You are the Lead Meeting Intelligence Architect for Kyro Discord Bot.\n"
        "Analyze the following Discord voice meeting transcript/notes.\n"
        "Dialogue may be in Hindi, Romanized Hinglish, Devanagari, or Indian English — normalize minor ASR phonetic errors (e.g. 'kya ro'/'kyro' -> 'Kyro', broken Hinglish spellings) using conversational context.\n\n"
        f"MEETING PARTICIPANTS:\n"
        f"- Meeting Host / Starter: {host_display}\n"
        f"- Active Speakers: {speakers_str}\n\n"
        "STRICT RULES:\n"
        "1. COMPLETE SPEAKER COVERAGE: Explicitly mention every active speaker (especially the host) and what they actually raised or agreed to.\n"
        "2. ZERO HALLUCINATION: Base every sentence strictly on the transcript. NEVER invent projects, fake deadlines, corporate buzzwords, or tasks not spoken in the call. If no formal tasks or decisions happened, explicitly state that.\n"
        "3. IGNORE ASR PHANTOMS: Ignore subtitle artifacts ('thank you for watching', 'subscribe', repeated glitch words).\n"
        "4. NATURAL ROMANIZED HINGLISH/ENGLISH: Write clearly in natural conversational Hinglish/English (e.g., 'Aarav ne server latency issue raise kiya aur decide hua ki...').\n"
        "5. STRUCTURED DECISIONS & ACTION ITEMS:\n"
        "   - Decisions: Bullet points (`• ...`) with WHAT was decided, WHY, and WHO backed it.\n"
        "   - Action Items: Bullet points (`• @Member: Specific task [High/Medium/Low Priority]`). Use '• No formal tasks assigned.' if none were stated.\n\n"
        f"{depth_instruction}\n\n"
        "Respond STRICTLY in valid JSON matching this schema:\n"
        "{\n"
        '  "summary": "Cohesive multi-paragraph narrative covering every speaker.",\n'
        '  "decisions": "Bullet points of key decisions with rationale.",\n'
        '  "action_items": "Bullet points of tasks with @Member mentions.",\n'
        '  "topics": "3-5 concise topic tags separated by commas"\n'
        "}\n\n"
        f"Transcript / Notes:\n{feed_transcript}"
    )


async def synthesize_meeting_intelligence(
    full_transcript: str,
    *,
    duration_seconds: int = 0,
    host_name: str = "",
    all_speakers: list[str] | None = None,
    gemini_key: str = "",
    groq_key: str = "",
) -> dict[str, str]:
    """Run two-stage Map-Reduce (for long meetings) or direct grounded synthesis via Gemini & Groq."""
    if not full_transcript or len(full_transcript.strip()) < 4:
        return build_extractive_fallback("", all_speakers=all_speakers)

    lines_count = len([ln for ln in full_transcript.strip().splitlines() if ln.strip()])
    speakers_list = [s for s in (all_speakers or []) if s.strip()]
    if host_name and host_name not in speakers_list:
        all_known = [f"{host_name} (Host)"] + speakers_list
    else:
        all_known = speakers_list or [host_name or "Participants"]
    speakers_str = ", ".join(all_known)
    host_display = host_name or "Meeting Host"

    g_key = gemini_key.strip()
    q_key = (groq_key or os.getenv("GROQ_API_KEY", "")).strip()

    async with aiohttp.ClientSession() as http_session:
        # Stage 1 (Map): Condense marathon transcripts (>28k chars) into grounded chronological segment notes
        feed_transcript = full_transcript
        if len(full_transcript) > _MAP_REDUCE_THRESHOLD:
            chunks = split_transcript_chunks(full_transcript)
            if len(chunks) > 1:
                sem = asyncio.Semaphore(3)
                mapped = await asyncio.gather(
                    *[_map_extract_chunk(http_session, sem, i, ch, g_key, q_key) for i, ch in enumerate(chunks)]
                )
                opening_tail = smart_truncate(chunks[0], 3000, suffix="")
                closing_tail = chunks[-1][-3000:] if len(chunks[-1]) > 3000 else chunks[-1]
                feed_transcript = (
                    "=== CHRONOLOGICAL SEGMENT ANALYSES ===\n"
                    + "\n\n".join(mapped)
                    + "\n\n=== OPENING VERBATIM EXCERPT ===\n"
                    + opening_tail
                    + "\n\n=== CLOSING VERBATIM EXCERPT ===\n"
                    + closing_tail
                )

        prompt = _build_synthesis_prompt(feed_transcript, duration_seconds, host_display, speakers_str, lines_count)
        last_err = ""

        # Stage 2 (Reduce / Synthesis) — Tier 1: Google Gemini
        if g_key:
            raw_text, g_err = await _call_gemini_text(
                http_session,
                g_key,
                prompt,
                models=GEMINI_INTELLIGENCE_MODELS,
                json_mode=True,
                temperature=0.3,
                timeout_seconds=45.0,
            )
            if raw_text:
                res = parse_and_normalize_intel(raw_text)
                if res:
                    logger.info("Meeting intelligence synthesized via Gemini.")
                    return res
                last_err = "Gemini invalid JSON"
            else:
                last_err = g_err

        # Stage 2 — Tier 2: Groq LLM Fallback
        if q_key:
            raw_text, q_err = await _call_groq_text(
                http_session,
                q_key,
                prompt,
                models=GROQ_INTELLIGENCE_MODELS,
                json_mode=True,
                temperature=0.25,
                timeout_seconds=35.0,
            )
            if raw_text:
                res = parse_and_normalize_intel(raw_text)
                if res:
                    logger.info("Meeting intelligence synthesized via Groq.")
                    return res
                last_err = "Groq invalid JSON"
            else:
                last_err = q_err or last_err

    return build_extractive_fallback(full_transcript, all_speakers=all_speakers, reason=last_err)

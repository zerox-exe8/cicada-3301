"""
Kyro Discord Bot - Meeting ASR & Intelligence Mixin
Multi-tier transcription (Groq Whisper, Gemini Audio, Google SR, faster-whisper)
and phantom speech hallucination filtering extracted cleanly from meeting.py.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import os

import aiohttp

from src.cogs.meeting._audio_sink import (
    FASTER_WHISPER_AVAILABLE,
    SPEECH_RECOGNITION_AVAILABLE,
    _get_whisper_model,
    sr,
)
from src.cogs.meeting._intelligence import (
    GEMINI_AUDIO_MODELS,
    smart_truncate,
    synthesize_meeting_intelligence,
)

logger = logging.getLogger("Kyro.Meeting")


class MeetingASRMixin:
    """Reusable speech-to-text, phantom filtering, and summarization helpers for MeetingCog."""

    @staticmethod
    def _get_gemini_key() -> str:
        """Retrieve Gemini API key from environment."""
        return os.getenv("GEMINI_API_KEY", "").strip()

    @staticmethod
    def _is_phantom_speech(text: str) -> bool:
        """
        Detect Whisper / ASR hallucinations generated on silent or low-energy audio chunks.
        Filters out common subtitle artifacts, looping tokens, and phantom phrases.
        """
        if not text:
            return True
        cleaned = text.strip()
        if len(cleaned) < 2:
            return True

        raw_lower = cleaned.lower()
        # Non-speech sound tags (e.g. [music], (music), [applause], <noise>)
        sound_tags = ("[music]", "(music)", "[applause]", "[laughter]", "[silence]", "[blank_audio]", "<noise>", "[cheering]", "(applause)", "(laughter)")
        if any(tag in raw_lower for tag in sound_tags):
            tag_stripped = raw_lower
            for tag in sound_tags:
                tag_stripped = tag_stripped.replace(tag, "")
            if len(tag_stripped.strip(" .,!?:;\"'()[]{}<>")) < 2:
                return True

        lower = cleaned.lower().strip(" .,!?:;\"'()[]{}<>")
        if not lower:
            return True

        # 1. Standalone Whisper silence hallucinations (deterministic outputs on ambient noise)
        standalone_phantoms = {
            "thank you",
            "thank you.",
            "thank you!",
            "thanks",
            "thanks.",
            "thanks!",
            "thank you so much",
            "thank you very much",
            "thank you guys",
            "thank you bye",
            "thank you so much bye",
            "thank you for listening",
            "thanks for listening",
            "bye",
            "bye bye",
            "bye-bye",
            "good night",
            "goodnight",
            "peace",
            "peace out",
            "shokriya",
            "dhanyawad",
            "you",
            "you.",
            "okay",
            "okay.",
            "yeah",
            "yeah.",
            "music",
            "applause",
            "laughter",
            "silence",
            "blank_audio",
            "noise",
            "thanks for watching",
            "thank you for watching",
        }
        if lower in standalone_phantoms:
            return True

        # If phrase is very short (1-3 words) and consists solely of gratitude/signoff tokens
        words = lower.split()
        if len(words) <= 3 and any(w in {"thank", "thanks"} for w in words):
            return True

        # 2. Known Whisper / YouTube / ASR phantom phrases
        phantom_phrases = (
            "thank you for watching",
            "thanks for watching",
            "thank you very much for watching",
            "thank you so much for watching",
            "thank you for listening",
            "thanks for listening",
            "please subscribe",
            "please like and subscribe",
            "like and subscribe",
            "like, share and subscribe",
            "don't forget to subscribe",
            "subscribe to my channel",
            "subscribe to the channel",
            "subtitles by",
            "subtitles translated by",
            "transcribed by",
            "captioned by",
            "translated by",
            "audio transcribed by",
            "amara.org",
            "all rights reserved",
            "see you in the next video",
            "see you next time",
            "welcome back to my channel",
            "i will see you in the next video",
            "bye bye",
            "bye-bye",
            "[music]",
            "(music)",
            "[applause]",
            "[laughter]",
            "[silence]",
            "[blank_audio]",
            "mbc",
            "al jazeera",
        )
        for p in phantom_phrases:
            if p in lower:
                if lower == p or len(lower) <= len(p) + 12:
                    return True

        # 2. Token repetition loops (e.g. "you you you you", "the the the the", "bye bye bye")
        words = lower.split()
        if len(words) >= 3:
            if len(set(words)) == 1:
                return True
            if len(words) >= 4 and len(set(words)) <= 2:
                most_freq = max(words.count(w) for w in set(words))
                if most_freq / len(words) >= 0.75:
                    return True

        # 3. Single filler artifact tokens on noise
        if len(words) == 1 and lower in {"so", "you", "and", "the", "um", "uh", "ah", "oh"}:
            return True

        return False

    @staticmethod
    def _merge_overlapping_texts(prev: str, curr: str) -> str:
        """
        Merge consecutive transcript turns from the same speaker, eliminating
        redundant duplicate phrases caused by chunk boundaries or ASR stutter.
        """
        p_strip = prev.strip()
        c_strip = curr.strip()
        if not p_strip:
            return c_strip
        if not c_strip:
            return p_strip

        # 1. Exact duplicates or complete substrings
        p_lower = p_strip.lower()
        c_lower = c_strip.lower()
        if c_lower == p_lower or c_lower in p_lower:
            return p_strip
        if p_lower in c_lower:
            return c_strip

        # 2. Suffix-prefix word overlap detection (up to 8 words)
        p_words = p_strip.split()
        c_words = c_strip.split()
        max_overlap = min(len(p_words), len(c_words), 8)
        for n in range(max_overlap, 0, -1):
            p_slice = [w.lower().strip(".,!?:;\"'") for w in p_words[-n:]]
            c_slice = [w.lower().strip(".,!?:;\"'") for w in c_words[:n]]
            if p_slice == c_slice:
                return " ".join(p_words + c_words[n:])

        return f"{p_strip} {c_strip}"

    @staticmethod
    def _smart_truncate(text: str, max_chars: int = 3800) -> str:
        """Intelligently truncate long text at natural sentence or paragraph boundaries."""
        return smart_truncate(text, max_chars=max_chars)

    async def _transcribe_audio_with_status(self, wav_io: io.BytesIO) -> tuple[str, bool]:
        """
        Multilingual and Indian regional speech-to-text pipeline.
        Returns (transcribed_text, had_transient_error) so callers can recover failed chunks.
        Tier 1: Groq Whisper-large-v3-turbo (with Romanized Hinglish context prompt).
        Tier 2: Google Gemini Multimodal Audio (gemini-flash-lite-latest & gemini-flash-latest).
        Tier 3: Google Speech Recognition (free fallback, hi-IN / en-IN / mr-IN).
        Tier 4: Local faster-whisper (if available).
        """
        try:
            wav_io.seek(0)
            wav_data = wav_io.read()
        except Exception:
            return "", False

        if not wav_data or len(wav_data) < 500:
            return "", False

        had_transient_error = False

        # Tier 1: Groq Whisper-large-v3-turbo (Ultra-fast ~200ms latency, high multilingual accuracy)
        groq_key = os.getenv("GROQ_API_KEY", "").strip()
        if groq_key:
            try:
                form = aiohttp.FormData()
                form.add_field("file", wav_data, filename="speaker.wav", content_type="audio/wav")
                form.add_field("model", "whisper-large-v3-turbo")
                form.add_field("temperature", "0.0")
                form.add_field(
                    "prompt",
                    "Haan bhai, Discord voice meeting start karte hain. Aaj Kyro bot ke bugs, server updates, API rate limits, aur deployment plan discuss karna hai. Sab log apna update de do.",
                )
                form.add_field("response_format", "json")
                headers = {
                    "Authorization": f"Bearer {groq_key}",
                    "User-Agent": "KyroMeetingAssistant/1.0",
                }

                async with aiohttp.ClientSession() as session:
                    async with session.post(
                        "https://api.groq.com/openai/v1/audio/transcriptions",
                        headers=headers,
                        data=form,
                        timeout=aiohttp.ClientTimeout(total=12.0),
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            txt = data.get("text", "").strip()
                            clean_txt = (
                                txt.replace("<noise>", "")
                                .replace("[silence]", "")
                                .replace("[blank_audio]", "")
                                .strip()
                            )
                            if clean_txt and len(clean_txt) >= 2 and not self._is_phantom_speech(clean_txt):
                                self._last_transcribe_diag = "Transcribed by Groq Whisper"
                                return clean_txt, False
                        else:
                            err_body = (await resp.text())[:120]
                            if resp.status in (429, 500, 502, 503, 504):
                                had_transient_error = True
                            logger.debug(f"Groq Whisper HTTP {resp.status}: {err_body}")
            except Exception as e:
                had_transient_error = True
                logger.debug(f"Groq Whisper exception: {e}")

        # Tier 2: Google Gemini Multimodal Audio (Fallback, ultra-accurate Hindi/Hinglish/English)
        gemini_key = self._get_gemini_key()
        if gemini_key:
            b64_audio = base64.b64encode(wav_data).decode("utf-8")
            headers = {"Content-Type": "application/json", "x-goog-api-key": gemini_key}
            prompt = (
                "You are an expert audio transcription system specializing in Indian speech and multilingual meetings. "
                "Transcribe the spoken audio verbatim in natural Romanized Hinglish or Indian English (or original Hindi/regional speech if purely regional). "
                "Output ONLY the transcribed words. Do not add timestamps (e.g. 00:00), speaker tags, commentary, or non-speech labels like <noise> or [silence]. "
                "If no human speech is spoken, output an empty response."
            )
            payload = {
                "contents": [{
                    "parts": [
                        {"inline_data": {"mime_type": "audio/wav", "data": b64_audio}},
                        {"text": prompt},
                    ]
                }],
                "generationConfig": {"temperature": 0.0},
            }

            async with aiohttp.ClientSession() as session:
                for g_model in GEMINI_AUDIO_MODELS:
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{g_model}:generateContent"
                    try:
                        async with session.post(
                            url,
                            headers=headers,
                            json=payload,
                            timeout=aiohttp.ClientTimeout(total=18.0),
                        ) as resp:
                            if resp.status == 200:
                                g_data = await resp.json()
                                candidates = g_data.get("candidates") or []
                                if candidates:
                                    content = candidates[0].get("content") or {}
                                    parts = content.get("parts") or []
                                    if parts:
                                        g_text = parts[0].get("text", "").strip()
                                        clean_text = (
                                            g_text.replace("<noise>", "")
                                            .replace("00:00", "")
                                            .replace("[silence]", "")
                                            .replace("[blank_audio]", "")
                                            .replace("EMPTY", "")
                                            .strip()
                                        )
                                        if clean_text and len(clean_text) >= 2 and not self._is_phantom_speech(clean_text):
                                            self._last_transcribe_diag = f"Transcribed by Gemini ({g_model})"
                                            return clean_text, False
                                        self._last_transcribe_diag = "Gemini: inaudible speech"
                                        return "", False
                                    self._last_transcribe_diag = "Gemini: no speech detected in audio"
                                else:
                                    self._last_transcribe_diag = "Gemini: empty response"
                            else:
                                err_txt = (await resp.text())[:150]
                                if resp.status in (429, 500, 502, 503, 504):
                                    had_transient_error = True
                                self._last_transcribe_diag = f"Gemini HTTP {resp.status}"
                                logger.debug(f"Gemini ({g_model}) HTTP {resp.status}: {err_txt}")
                    except Exception as e:
                        had_transient_error = True
                        self._last_transcribe_diag = f"Gemini timeout/error: {e}"
                        logger.debug(f"Gemini ({g_model}) transcription failed: {e}")

        # Tier 3: Google Speech Recognition (Free fallback, specialized for Indian dialects)
        if SPEECH_RECOGNITION_AVAILABLE and sr is not None:
            try:
                def _run_google_sr() -> str:
                    recognizer = sr.Recognizer()
                    recognizer.dynamic_energy_threshold = True
                    recognizer.energy_threshold = 20
                    recognizer.pause_threshold = 0.5
                    with sr.AudioFile(io.BytesIO(wav_data)) as source:
                        audio = recognizer.record(source)
                    for lang in ["hi-IN", "en-IN", "mr-IN"]:
                        try:
                            res = recognizer.recognize_google(audio, language=lang)
                            if res and len(res.strip()) >= 2 and not self._is_phantom_speech(res.strip()):
                                return res.strip()
                        except sr.UnknownValueError:
                            continue
                        except Exception:
                            continue
                    return ""

                sr_result = await asyncio.to_thread(_run_google_sr)
                if sr_result and not self._is_phantom_speech(sr_result):
                    self._last_transcribe_diag = "Transcribed by Google SR"
                    return sr_result, False
                if not getattr(self, "_last_transcribe_diag", None):
                    self._last_transcribe_diag = "Google SR: inaudible speech"
            except Exception as e:
                had_transient_error = True
                self._last_transcribe_diag = f"Google SR error: {e}"
                logger.debug(f"Notice from Google Speech Recognition: {e}")

        # Tier 4: Local faster-whisper (if available)
        if FASTER_WHISPER_AVAILABLE:
            try:
                def _run_faster_whisper() -> str:
                    model = _get_whisper_model()
                    segments, _ = model.transcribe(
                        io.BytesIO(wav_data),
                        beam_size=1,
                        vad_filter=True,
                    )
                    text = " ".join(s.text.strip() for s in segments if s.text.strip())
                    return text.strip()

                whisper_text = await asyncio.to_thread(_run_faster_whisper)
                if whisper_text and len(whisper_text) >= 2 and not self._is_phantom_speech(whisper_text):
                    return whisper_text, False
            except Exception as e:
                logger.debug(f"faster-whisper transcription error: {e}")

        return "", had_transient_error

    async def _transcribe_audio(self, wav_io: io.BytesIO) -> str:
        """Transcribe a WAV audio buffer and return clean text (empty string if silent/failed)."""
        text, _ = await self._transcribe_audio_with_status(wav_io)
        return text

    async def _generate_meeting_intelligence(
        self,
        full_transcript: str,
        duration_seconds: int = 0,
        host_name: str = "",
        all_speakers: list[str] | None = None,
    ) -> dict[str, str]:
        """Synthesize meeting transcript into a structured executive report via Gemini / Groq."""
        return await synthesize_meeting_intelligence(
            full_transcript,
            duration_seconds=duration_seconds,
            host_name=host_name,
            all_speakers=all_speakers,
            gemini_key=self._get_gemini_key(),
            groq_key=os.getenv("GROQ_API_KEY", "").strip(),
        )


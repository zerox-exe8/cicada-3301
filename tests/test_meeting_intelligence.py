from __future__ import annotations

import array
import builtins
import struct
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.cogs.meeting._intelligence import (
    build_extractive_fallback,
    build_speaker_transcripts,
    clean_and_coalesce_timeline,
    fit_meeting_card_sections,
    format_chronological_transcript,
    parse_and_normalize_intel,
    smart_truncate,
    split_transcript_chunks,
    synthesize_meeting_intelligence,
)
from src.cogs.meeting.meeting import MeetingAudioSink, MeetingCog


def test_smart_truncate_strict_limit() -> None:
    text = ("First paragraph sentence one. First paragraph sentence two.\n\n" * 20).strip()
    truncated = smart_truncate(text, max_chars=220)
    assert len(truncated) <= 220
    assert truncated.endswith("...")

    short = "Short clean line."
    assert smart_truncate(short, max_chars=220) == short


def test_fit_meeting_card_sections_stays_within_discord_v2_budget() -> None:
    summary = ("Aarav ne server latency aur audio capture issue detail mein explain kiya. " * 45).strip()
    decisions = "\n".join(f"• Decision {i}: Optimize queue and retry handling across nodes." for i in range(30))
    actions = "\n".join(f"• @Member{i}: Deploy patch and monitor metrics [High Priority]" for i in range(30))
    enabled = {"summary", "decisions", "action_items", "topics"}

    fixed_overhead = 550
    fitted = fit_meeting_card_sections(
        summary, decisions, actions, enabled, fixed_overhead=fixed_overhead, total_limit=3900
    )
    total_chars = fixed_overhead + len(fitted["summary"]) + len(fitted["decisions"]) + len(fitted["action_items"])
    assert total_chars <= 3900
    assert fitted["summary"]
    assert fitted["decisions"]
    assert fitted["action_items"]


def test_fit_meeting_card_sections_redistributes_unused_budget() -> None:
    summary = ("Detailed discussion about meeting summary architecture and Hinglish ASR tuning. " * 28).strip()
    decisions = "• No explicit decisions recorded."
    actions = "• No formal tasks assigned."

    fitted = fit_meeting_card_sections(
        summary, decisions, actions, {"summary", "decisions", "action_items"}, fixed_overhead=500, total_limit=3900
    )
    assert fitted["decisions"] == decisions
    assert fitted["action_items"] == actions
    assert len(fitted["summary"]) > 1800


def test_clean_and_coalesce_timeline_sorts_filters_and_merges() -> None:
    timeline = [
        (12.0, "Riya", "deploy kar dete hain"),
        (4.0, "Aarav", "thank you for watching"),
        (2.0, "Aarav", "Aaj hum Kyro meeting module fix karenge"),
        (5.0, "Aarav", "meeting module fix karenge aur tests chalayenge."),
        (10.0, "Riya", "Haan, tests ke baad deploy kar dete hain"),
    ]
    coalesced = clean_and_coalesce_timeline(
        timeline,
        MeetingCog._is_phantom_speech,
        MeetingCog._merge_overlapping_texts,
        coalesce_gap_seconds=4.5,
    )
    assert len(coalesced) == 2
    assert coalesced[0][1] == "Aarav"
    assert coalesced[0][0] == 2.0
    assert coalesced[0][2] == "Aaj hum Kyro meeting module fix karenge aur tests chalayenge."
    assert coalesced[1][1] == "Riya"
    assert "Haan, tests ke baad deploy kar dete hain" == coalesced[1][2]

    speakers = build_speaker_transcripts(coalesced)
    assert [s[0] for s in speakers] == ["Aarav", "Riya"]

    formatted = format_chronological_transcript(coalesced)
    assert "[00:02] Aarav:" in formatted
    assert "[00:10] Riya:" in formatted


def test_split_transcript_chunks_preserves_lines_with_overlap() -> None:
    lines = [f"[00:{i:02d}] Speaker: Line number {i} discussing Kyro." for i in range(60)]
    transcript = "\n".join(lines)
    chunks = split_transcript_chunks(transcript, chunk_char_limit=600, overlap_lines=2)
    assert len(chunks) >= 3
    assert "[00:00]" in chunks[0]
    assert "[00:59]" in chunks[-1]


def test_parse_and_normalize_intel_handles_fences_and_lists() -> None:
    raw = """Here is the report:
```json
{
  "summary": "Aarav aur Riya ne meeting summary pipeline ke fixes finalize kiye.",
  "decisions": ["Gemini flash model use hoga", "Components V2 4000 char cap enforce hoga"],
  "action_items": [{"person": "Aarav", "task": "Unit tests add karo", "priority": "High"}],
  "topics": "Meeting AI, Hinglish ASR"
}
```"""
    parsed = parse_and_normalize_intel(raw)
    assert parsed is not None
    assert "Aarav aur Riya" in parsed["summary"]
    assert "• Gemini flash model use hoga" in parsed["decisions"]
    assert "• @Aarav: Unit tests add karo [High]" in parsed["action_items"]
    assert parsed["topics"] == "Meeting AI, Hinglish ASR"
    assert parse_and_normalize_intel("{}") is None


def test_build_extractive_fallback_includes_real_excerpts() -> None:
    transcript = "[00:05] Aarav: Audioop missing hone se problem aa rahi hai.\n[00:12] Riya: Haan audioop-lts add karte hain."
    fb = build_extractive_fallback(transcript, all_speakers=["Aarav", "Riya"], reason="HTTP 429")
    assert "HTTP 429" in fb["summary"]
    assert "Audioop missing" in fb["summary"]
    assert "Aarav, Riya" in fb["summary"]


@pytest.mark.asyncio
async def test_synthesize_meeting_intelligence_falls_back_to_groq_and_handles_map_reduce() -> None:
    class _FakeResp:
        def __init__(self, status: int, payload: dict) -> None:
            self.status = status
            self._payload = payload

        async def __aenter__(self) -> _FakeResp:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def json(self) -> dict:
            return self._payload

        async def text(self) -> str:
            return str(self._payload)

    calls: list[str] = []

    class _FakeSession:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        def post(self, url: str, **kwargs: object) -> _FakeResp:
            calls.append(url)
            if "generativelanguage.googleapis.com" in url:
                return _FakeResp(429, {"error": "rate_limited"})
            return _FakeResp(
                200,
                {
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"summary": "Aarav aur Riya ne audio pipeline aur summary cap fix discuss kiya.", '
                                    '"decisions": "• audioop-lts add hoga.", '
                                    '"action_items": "• @Aarav: Verify gate chalayega [High]", '
                                    '"topics": "Audio, Summary"}'
                                )
                            }
                        }
                    ]
                },
            )

    with patch("src.cogs.meeting._intelligence.aiohttp.ClientSession", _FakeSession):
        intel = await synthesize_meeting_intelligence(
            "[00:01] Aarav: audioop-lts add kar dete hain.\n[00:05] Riya: Haan bilkul.",
            duration_seconds=120,
            host_name="Aarav",
            all_speakers=["Aarav", "Riya"],
            gemini_key="dummy-gemini",
            groq_key="dummy-groq",
        )

    assert "Aarav aur Riya" in intel["summary"]
    assert "audioop-lts" in intel["decisions"]
    assert any("generativelanguage.googleapis.com" in u for u in calls)
    assert any("api.groq.com" in u for u in calls)


def test_sink_pure_python_downsample_and_timed_pop() -> None:
    sink = MeetingAudioSink(noise_gate=0)
    # 960 stereo 48kHz samples (20ms) with a clear 1kHz-like speech amplitude
    stereo_samples: list[int] = []
    for i in range(960):
        val = 3000 if (i % 12) < 6 else -3000
        stereo_samples.extend((val, val))
    pcm_48k_stereo = struct.pack(f"<{len(stereo_samples)}h", *stereo_samples)

    fake_user = SimpleNamespace(id=12345, display_name="Aarav", bot=False)
    fake_packet = SimpleNamespace(ssrc=999, decrypted_data=b"\x01\x02\x03")
    fake_data = SimpleNamespace(packet=fake_packet, pcm=pcm_48k_stereo)

    real_import = builtins.__import__

    def _no_audioop_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "audioop":
            raise ImportError("Simulated Python 3.13 without audioop")
        return real_import(name, *args, **kwargs)

    # Feed 35 packets (~700ms) with audioop disabled to verify anti-aliased pure-Python fallback
    with patch("builtins.__import__", side_effect=_no_audioop_import):
        for _ in range(35):
            sink.write(fake_user, fake_data)

    assert sink.decoded_frames == 35
    assert len(sink.speaker_buffers[12345]) > int(16000 * 2 * 0.6)

    # Force pause elapsed >= 1.8s
    original_start = sink.speaker_buffer_start[12345]
    sink.speaker_last_active[12345] = time.time() - 2.5

    with patch("builtins.__import__", side_effect=_no_audioop_import):
        ready = sink.pop_ready_speaker_chunks(max_chunk_duration=25.0, pause_threshold=1.8)

    assert len(ready) == 1
    uid, name, chunk_pcm, chunk_start = ready[0]
    assert uid == 12345
    assert name == "Aarav"
    assert chunk_start == original_start
    assert len(array.array("h", chunk_pcm)) > 0

    # Ensure MeetingCog._get_gemini_key never returns hardcoded secret when env is unset
    with patch.dict("os.environ", {}, clear=True):
        assert MeetingCog._get_gemini_key() == ""

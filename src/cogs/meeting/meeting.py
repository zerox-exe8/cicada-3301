from __future__ import annotations

import array
import asyncio
import base64
import io
import logging
import os
import struct
import threading
import time
import wave
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Optional

import aiohttp
import discord
from discord.ext import commands, tasks

from src.cogs.meeting._intelligence import (
    GEMINI_AUDIO_MODELS,
    GROQ_INTELLIGENCE_MODELS,
    build_speaker_transcripts,
    clean_and_coalesce_timeline,
    fit_meeting_card_sections,
    format_chronological_transcript,
    smart_truncate,
    synthesize_meeting_intelligence,
)
from src.cogs.meeting._schedule_view import MeetingScheduleWizard
from src.repositories.meeting_repo import MeetingRepository
from src.utils.tasks import create_tracked_task

try:
    import discord.ext.voice_recv as voice_recv
    VOICE_RECV_AVAILABLE = True
    AudioSinkBase = voice_recv.AudioSink

    # Persistent hooks cache to ensure monkey-patches wrap the original methods
    # safely even across cog reloads without stacking or wrapping recursively.
    # Unwind any previously monkey-patched functions across hot-reloads to guarantee clean baseline
    import importlib

    import davey
    import discord.ext.voice_recv.opus as _vropus
    import discord.ext.voice_recv.reader as _vrreader
    import discord.gateway as _gw
    import discord.voice_state as _vs
    if getattr(_gw.DiscordVoiceWebSocket.received_message, "__name__", "").startswith("_patched"):
        _gw = importlib.reload(_gw)
    if getattr(_vropus.PacketDecoder._dave_decrypt_inner, "__name__", "").startswith("_patched"):
        _vropus = importlib.reload(_vropus)
    if getattr(_vs.VoiceConnectionState.reinit_dave_session, "__name__", "").startswith("_patched"):
        _vs = importlib.reload(_vs)

    # 1. Discord.py bug workaround: SocketReader starts paused and clears _idle_paused.
    def _fixed_socket_reader_register(self, callback) -> None:
        self._callbacks.append(callback)
        self._idle_paused = False
        self._running.set()

    _vs.SocketReader.register = _fixed_socket_reader_register

    def _record_dave_event(state: Any, event: str) -> None:
        sink = getattr(state, "_kyro_sink", None)
        if sink is not None:
            events = getattr(sink, "_dave_events", None)
            if isinstance(events, list) and len(events) < 50:
                events.append(event)

    # 2. Preserve and restore DAVE external sender across session reinits
    _orig_reinit_dave_session = getattr(_vs.VoiceConnectionState, "_kyro_orig_reinit_dave", None)
    if _orig_reinit_dave_session is None:
        _orig_reinit_dave_session = _vs.VoiceConnectionState.reinit_dave_session
        _vs.VoiceConnectionState._kyro_orig_reinit_dave = _orig_reinit_dave_session

    async def _patched_reinit_dave_session(self: _vs.VoiceConnectionState) -> None:
        await _orig_reinit_dave_session(self)
        _record_dave_event(self, f"reinit(v{self.dave_protocol_version})")
        if self.dave_session is not None:
            cached_ext = getattr(self, "_dave_external_sender", None)
            if cached_ext:
                try:
                    self.dave_session.set_external_sender(cached_ext)
                    logger.info("Restored external sender on reinitialized DAVE session.")
                except Exception as e:
                    logger.warning(f"Error restoring external sender: {e}")

    _vs.VoiceConnectionState.reinit_dave_session = _patched_reinit_dave_session

    # 3. Discord.py DAVE Voice WebSocket Patch:
    _orig_voice_ws_received_message = getattr(_gw.DiscordVoiceWebSocket, "_kyro_orig_ws_recv_msg", None)
    if _orig_voice_ws_received_message is None:
        _orig_voice_ws_received_message = _gw.DiscordVoiceWebSocket.received_message
        _gw.DiscordVoiceWebSocket._kyro_orig_ws_recv_msg = _orig_voice_ws_received_message

    _orig_voice_ws_received_binary_message = getattr(_gw.DiscordVoiceWebSocket, "_kyro_orig_ws_recv_bin", None)
    if _orig_voice_ws_received_binary_message is None:
        _orig_voice_ws_received_binary_message = _gw.DiscordVoiceWebSocket.received_binary_message
        _gw.DiscordVoiceWebSocket._kyro_orig_ws_recv_bin = _orig_voice_ws_received_binary_message

    async def _patched_voice_ws_received_message(self: _gw.DiscordVoiceWebSocket, msg: dict[str, Any]) -> None:
        try:
            op = msg.get("op")
            data = msg.get("d") or {}
            state = self._connection

            if op == self.DAVE_PREPARE_EPOCH:
                epoch = data.get("epoch")
                proto_ver = data.get("protocol_version", 1)
                _record_dave_event(state, f"op24_epoch({epoch})")
                logger.info(f"DAVE Voice Gateway: DAVE_PREPARE_EPOCH (epoch={epoch}, proto_ver={proto_ver})")
                if epoch == 1:
                    state.dave_protocol_version = proto_ver
                    try:
                        await state.reinit_dave_session()
                        logger.info(f"Initialized DAVE v{proto_ver} session and sent MLS Key Package.")
                    except Exception as e:
                        logger.warning(f"Error during DAVE reinit: {e}")
                return

            elif op == self.DAVE_PREPARE_TRANSITION:
                transition_id = data.get("transition_id")
                proto_ver = data.get("protocol_version", 1)
                _record_dave_event(state, f"op21_prep({transition_id})")
                logger.info(f"DAVE Voice Gateway: DAVE_PREPARE_TRANSITION (transition_id={transition_id}, proto_ver={proto_ver})")
                if transition_id is not None:
                    state.dave_pending_transitions[transition_id] = proto_ver
                    if state.dave_session and hasattr(state.dave_session, "prepare_transition"):
                        try:
                            state.dave_session.prepare_transition(transition_id, proto_ver)
                        except Exception as pe:
                            logger.warning(f"Error preparing transition {transition_id} on dave_session: {pe}")
                    if transition_id == 0:
                        await state._execute_transition(transition_id)
                        if state.dave_session and hasattr(state.dave_session, "execute_transition"):
                            try:
                                state.dave_session.execute_transition(0)
                            except Exception as de_err:
                                logger.debug(f"DAVE transition 0 execute notice: {de_err}")
                    else:
                        if proto_ver == 0 and state.dave_session:
                            try:
                                state.dave_session.set_passthrough_mode(True, 120)
                            except Exception as pt_err:
                                logger.debug(f"DAVE passthrough mode notice: {pt_err}")
                        await self.send_transition_ready(transition_id)
                return

            elif op == self.DAVE_EXECUTE_TRANSITION:
                transition_id = data.get("transition_id")
                _record_dave_event(state, f"op22_exec({transition_id})")
                logger.info(f"DAVE Voice Gateway: DAVE_EXECUTE_TRANSITION (transition_id={transition_id})")
                if transition_id is not None:
                    if state.dave_session and hasattr(state.dave_session, "execute_transition"):
                        try:
                            state.dave_session.execute_transition(transition_id)
                            logger.info(f"Executed transition {transition_id} on dave_session (ready={getattr(state.dave_session, 'ready', False)})")
                        except Exception as ee:
                            logger.warning(f"Error executing transition {transition_id} on dave_session: {ee}")
                    await state._execute_transition(transition_id)
                return

            return await _orig_voice_ws_received_message(self, msg)
        except Exception as ws_text_err:
            logger.error(f"Error in DAVE voice WS text message: {ws_text_err}", exc_info=True)
            _record_dave_event(self._connection, f"ws_txt_err:{ws_text_err}")

    async def _patched_voice_ws_received_binary_message(self: _gw.DiscordVoiceWebSocket, msg: bytes) -> None:
        try:
            if len(msg) >= 3:
                self.seq_ack = struct.unpack_from(">H", msg, 0)[0]
                op = msg[2]
                state = self._connection
                if state.dave_session is None and op in (
                    self.MLS_EXTERNAL_SENDER,
                    self.MLS_PROPOSALS,
                    self.MLS_ANNOUNCE_COMMIT_TRANSITION,
                    self.MLS_WELCOME,
                ):
                    state.dave_protocol_version = max(getattr(state, "dave_protocol_version", 1), 1)
                    try:
                        await state.reinit_dave_session()
                        logger.info("Initialized DAVE session from incoming MLS binary message.")
                    except Exception as e:
                        logger.warning(f"DAVE binary pre-init error: {e}")

                if state.dave_session is None:
                    return

                if op == self.MLS_EXTERNAL_SENDER:
                    ext_data = msg[3:]
                    state._dave_external_sender = ext_data
                    _record_dave_event(state, "op25_ext")
                    try:
                        state.dave_session.set_external_sender(ext_data)
                        logger.info("DAVE MLS external sender set.")
                    except Exception as e:
                        logger.warning(f"DAVE set_external_sender error: {e}")
                        _record_dave_event(state, f"ext_err:{e}")
                    return

                elif op == self.MLS_PROPOSALS:
                    optype = msg[3]
                    _record_dave_event(state, f"op27_prop({optype})")
                    try:
                        result = state.dave_session.process_proposals(
                            davey.ProposalsOperationType.append if optype == 0 else davey.ProposalsOperationType.revoke,
                            msg[4:],
                        )
                        if isinstance(result, davey.CommitWelcome):
                            await self.send_binary(
                                self.MLS_COMMIT_WELCOME,
                                result.commit + result.welcome if result.welcome else result.commit,
                            )
                        logger.info(f"DAVE MLS proposals processed (optype={optype}).")
                    except Exception as e:
                        logger.warning(f"DAVE process_proposals error: {e}")
                        _record_dave_event(state, f"prop_err:{e}")
                    return

                elif op == self.MLS_ANNOUNCE_COMMIT_TRANSITION:
                    transition_id = struct.unpack_from(">H", msg, 3)[0]
                    _record_dave_event(state, f"op29_com({transition_id})")
                    try:
                        state.dave_session.process_commit(msg[5:])
                        if hasattr(state.dave_session, "prepare_transition"):
                            try:
                                state.dave_session.prepare_transition(transition_id, state.dave_protocol_version)
                            except Exception as prep_err:
                                logger.debug(f"DAVE prepare transition notice: {prep_err}")
                        if transition_id != 0:
                            state.dave_pending_transitions[transition_id] = state.dave_protocol_version
                            await self.send_transition_ready(transition_id)
                        else:
                            if hasattr(state.dave_session, "execute_transition"):
                                try:
                                    state.dave_session.execute_transition(0)
                                except Exception as exec_err:
                                    logger.debug(f"DAVE commit execute transition 0 notice: {exec_err}")
                        ready = getattr(state.dave_session, "ready", False)
                        logger.info(f"DAVE MLS commit processed for transition {transition_id} (ready={ready}).")
                    except Exception as e:
                        logger.warning(f"DAVE MLS process_commit failed for transition {transition_id}: {e}")
                        _record_dave_event(state, f"com_err:{e}")
                        await state._recover_from_invalid_commit(transition_id)
                    return

                elif op == self.MLS_WELCOME:
                    transition_id = struct.unpack_from(">H", msg, 3)[0]
                    welcome_data = msg[5:]
                    _record_dave_event(state, f"op30_wel({transition_id})")
                    try:
                        try:
                            state.dave_session.process_welcome(welcome_data)
                        except TypeError:
                            vc = getattr(state, "voice_client", None)
                            guild = getattr(vc, "guild", None)
                            uids = [m.id for m in getattr(guild, "members", [])] if guild else []
                            state.dave_session.process_welcome(welcome_data, uids)

                        if hasattr(state.dave_session, "prepare_transition"):
                            try:
                                state.dave_session.prepare_transition(transition_id, state.dave_protocol_version)
                            except Exception as prep_err:
                                logger.debug(f"DAVE welcome prepare transition notice: {prep_err}")

                        if transition_id != 0:
                            state.dave_pending_transitions[transition_id] = state.dave_protocol_version
                            await self.send_transition_ready(transition_id)
                        else:
                            if hasattr(state.dave_session, "execute_transition"):
                                try:
                                    state.dave_session.execute_transition(0)
                                except Exception as exec_err:
                                    logger.debug(f"DAVE welcome execute transition 0 notice: {exec_err}")
                        ready = getattr(state.dave_session, "ready", False)
                        logger.info(f"DAVE MLS welcome processed for transition {transition_id} (ready={ready}).")
                    except Exception as e:
                        logger.warning(f"DAVE MLS process_welcome failed for transition {transition_id}: {e}")
                        _record_dave_event(state, f"wel_err:{e}")
                        await state._recover_from_invalid_commit(transition_id)
                    return

            return await _orig_voice_ws_received_binary_message(self, msg)
        except Exception as ws_bin_err:
            logger.error(f"Error in DAVE voice WS binary message: {ws_bin_err}", exc_info=True)
            _record_dave_event(self._connection, f"ws_bin_err:{ws_bin_err}")

    _gw.DiscordVoiceWebSocket.received_message = _patched_voice_ws_received_message
    _gw.DiscordVoiceWebSocket.received_binary_message = _patched_voice_ws_received_binary_message

    # 4. Discord-ext-voice-recv DAVE Decryption & Ciphertext Guard:
    _orig_dave_decrypt_inner = getattr(_vropus.PacketDecoder, "_kyro_orig_dave_decrypt_inner", None)
    if _orig_dave_decrypt_inner is None:
        _orig_dave_decrypt_inner = _vropus.PacketDecoder._dave_decrypt_inner
        _vropus.PacketDecoder._kyro_orig_dave_decrypt_inner = _orig_dave_decrypt_inner

    def _patched_dave_decrypt_inner(self: _vropus.PacketDecoder, packet: Any) -> bool:
        sink = getattr(self, "sink", None)
        if packet.is_silence():
            if sink:
                sink._silence_pkts = getattr(sink, "_silence_pkts", 0) + 1
            return True

        vc = getattr(self.sink, "voice_client", None) if self.sink else None
        state = getattr(vc, "_connection", None)
        session = getattr(state, "dave_session", None)
        dave_ver = getattr(state, "dave_protocol_version", 0)

        # Plain opus (non-DAVE channel or protocol version 0)
        if dave_ver == 0 or session is None:
            return _orig_dave_decrypt_inner(self, packet)

        user_id = self._cached_id
        if user_id is None and vc:
            user_id = self._cached_id = vc._get_id_from_ssrc(self.ssrc)
        if user_id is None:
            if sink:
                sink._dave_fail = getattr(sink, "_dave_fail", 0) + 1
                sink._last_dave_err = f"ssrc {self.ssrc} unmapped"
            self._dave_log_drop("ssrc not mapped to a user yet")
            return False

        # Attempt decryption using MLS session ratchet keys
        try:
            packet.decrypted_data = session.decrypt(
                int(user_id), davey.MediaType.audio, bytes(packet.decrypted_data)
            )
            if sink:
                sink._dave_succ = getattr(sink, "_dave_succ", 0) + 1
                if user_id:
                    sink._ssrc_to_uid[self.ssrc] = user_id
                    if vc and getattr(vc, "guild", None):
                        m = vc.guild.get_member(user_id)
                        if m:
                            sink.speaker_names[user_id] = m.display_name
                        elif user_id not in sink.speaker_names:
                            sink.speaker_names[user_id] = f"User-{user_id}"
            return True
        except BaseException as e:
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            err_msg = str(e) or repr(e)
            if "UnencryptedWhenPassthroughDisabled" in err_msg:
                if sink:
                    sink._dave_pass = getattr(sink, "_dave_pass", 0) + 1
                try:
                    session.set_passthrough_mode(True, 120)
                except Exception as pt_err:
                    logger.debug(f"Passthrough mode activation notice: {pt_err}")
                return _orig_dave_decrypt_inner(self, packet)

            if getattr(session, "can_passthrough", None):
                try:
                    if session.can_passthrough(int(user_id)):
                        if sink:
                            sink._dave_pass = getattr(sink, "_dave_pass", 0) + 1
                        return _orig_dave_decrypt_inner(self, packet)
                except Exception as cp_err:
                    logger.debug(f"Can passthrough check notice: {cp_err}")

            if sink:
                sink._last_dave_err = err_msg
                sink._dave_fail = getattr(sink, "_dave_fail", 0) + 1
            self._dave_log_drop(f"DAVE decrypt error: {err_msg}")
            return False

    _vropus.PacketDecoder._dave_decrypt_inner = _patched_dave_decrypt_inner

    # 5. Strip RTP padding when packet.padding is True (RFC 3550 Section 5.1).
    _orig_packet_decryptor_init = getattr(_vrreader.PacketDecryptor, "_kyro_orig_init", None)
    if _orig_packet_decryptor_init is None:
        _orig_packet_decryptor_init = _vrreader.PacketDecryptor.__init__
        _vrreader.PacketDecryptor._kyro_orig_init = _orig_packet_decryptor_init

    def _patched_packet_decryptor_init(self: Any, mode: Any, secret_key: bytes) -> None:
        _orig_packet_decryptor_init(self, mode, secret_key)
        _raw_decrypt_rtp = self.decrypt_rtp

        def _safe_decrypt_rtp(packet: Any) -> bytes:
            result = _raw_decrypt_rtp(packet)
            if getattr(packet, "padding", False) and result:
                pad_len = result[-1]
                if 0 < pad_len <= len(result):
                    result = result[:-pad_len]
            return result

        self.decrypt_rtp = _safe_decrypt_rtp

    _vrreader.PacketDecryptor.__init__ = _patched_packet_decryptor_init

except (ImportError, Exception):
    voice_recv = None
    VOICE_RECV_AVAILABLE = False
    AudioSinkBase = object

try:
    from faster_whisper import WhisperModel
    _whisper_model: Optional[WhisperModel] = None

    def _get_whisper_model() -> WhisperModel:
        global _whisper_model
        if _whisper_model is None:
            # Load tiny model with int8 quantization on CPU for instant sub-second inference and low memory footprint (<150MB)
            _whisper_model = WhisperModel("tiny", device="cpu", compute_type="int8")
        return _whisper_model

    FASTER_WHISPER_AVAILABLE = True
except Exception:
    _whisper_model = None
    FASTER_WHISPER_AVAILABLE = False

try:
    import speech_recognition as sr
    SPEECH_RECOGNITION_AVAILABLE = True
except (ImportError, Exception):
    sr = None
    SPEECH_RECOGNITION_AVAILABLE = False

from src.cogs.meeting._setup_view import MeetingSetupWizard, ensure_meeting_channel
from src.core.context import CustomContext
from src.utils.containers import KyroContainer, send_container_response

if TYPE_CHECKING:
    from src.core.bot import KyroBot

logger = logging.getLogger("Kyro.Meeting")


class MeetingAudioSink(AudioSinkBase):
    """
    High-performance Voice Sink for multi-speaker meetings.
    Downsamples 48kHz stereo to 16kHz mono PCM using fast array operations,
    buffers per speaker (with SSRC resolution and buffer merging),
    and optimizes audio for high-accuracy Gemini/Whisper transcription.
    """

    def __init__(self, noise_gate: int = 0) -> None:
        super().__init__()
        self.noise_gate = noise_gate
        self.speaker_buffers: dict[Any, bytearray] = {}
        self.speaker_names: dict[Any, str] = {}
        self.speaker_chunks: dict[Any, int] = {}
        self.speaker_peaks: dict[Any, int] = {}
        self.speaker_last_active: dict[Any, float] = {}
        self.speaker_buffer_start: dict[Any, float] = {}
        self._ssrc_to_uid: dict[int, Any] = {}
        self._voice_client: Optional[Any] = None
        self.packet_count: int = 0
        self.decoded_frames: int = 0
        self.total_pcm_bytes: int = 0
        self._silence_pkts: int = 0
        self._dave_succ: int = 0
        self._dave_fail: int = 0
        self._dave_pass: int = 0
        self._last_dave_err: str = "none"
        self._dave_events: list[str] = []
        self._ssrc_counts: dict[int, int] = {}
        self._first_hex: str = ""
        self._min_payload_len: int = 999999
        self._max_payload_len: int = 0
        self._opus_err_count: int = 0
        # Dedicated per-SSRC Opus decoders and filter states
        self._opus_decoders: dict[int, Any] = {}
        self._ratecv_states: dict[int, Any] = {}
        self.speaker_has_speech: dict[Any, bool] = {}
        self._buffer_lock = threading.Lock()

    def wants_opus(self) -> bool:
        """Request decoded PCM frames from voice_recv's PacketDecoder.
        With DAVE MLS decryption active, PacketDecoder manages the jitter buffer,
        packet loss concealment (PLC), and libopus decoding natively into data.pcm.
        """
        return False

    def write(self, user: Optional[discord.Member | discord.User], data: voice_recv.VoiceData) -> None:
        """Receive decoded PCM frame from voice_recv, downsample to 16kHz mono, and buffer per speaker."""
        try:
            self.packet_count += 1
            ssrc = getattr(data.packet, "ssrc", None) if hasattr(data, "packet") else 0
            if ssrc:
                self._ssrc_counts[ssrc] = self._ssrc_counts.get(ssrc, 0) + 1

            # Ignore synthesized SFU silence packets
            from discord.ext.voice_recv.rtp import SilencePacket
            if isinstance(data.packet, SilencePacket):
                self._silence_pkts += 1
                return

            # --- Absolute Bot and Echo Isolation ---
            vc = getattr(self, "voice_client", None) or getattr(self, "_voice_client", None)
            bot_id = None
            if vc:
                if hasattr(vc, "client") and vc.client and vc.client.user:
                    bot_id = vc.client.user.id
                guild = getattr(vc, "guild", None)
                if guild and guild.me:
                    bot_id = bot_id or guild.me.id

            if user and (getattr(user, "bot", False) or (bot_id and user.id == bot_id)):
                return

            # Check if SSRC belongs to bot
            if ssrc and vc:
                resolved_id = getattr(vc, "_get_id_from_ssrc", lambda s: None)(ssrc)
                if resolved_id and bot_id and resolved_id == bot_id:
                    return
                if resolved_id and guild:
                    m = guild.get_member(resolved_id)
                    if m and getattr(m, "bot", False):
                        return

            # --- Extract Decoded PCM or Decrypted Opus Frame ---
            pcm: Optional[bytes] = getattr(data, "pcm", None)
            if not pcm or len(pcm) < 12:
                opus_bytes: Optional[bytes] = getattr(data, "opus", None)
                if not opus_bytes and hasattr(data, "packet"):
                    raw = getattr(data.packet, "decrypted_data", None)
                    if raw:
                        opus_bytes = bytes(raw)

                if opus_bytes:
                    if opus_bytes in (b"\xf8\xff\xfe", b"\x78\r:") or len(opus_bytes) <= 3:
                        self._silence_pkts += 1
                        return

                    payload_len = len(opus_bytes)
                    if payload_len < self._min_payload_len:
                        self._min_payload_len = payload_len
                    if payload_len > self._max_payload_len:
                        self._max_payload_len = payload_len

                    ssrc_key: int = ssrc or 0
                    if ssrc_key not in self._opus_decoders:
                        try:
                            import discord.opus as _dopus
                            self._opus_decoders[ssrc_key] = _dopus.Decoder()
                        except Exception as op_err:
                            logger.debug(f"Opus decoder init notice for ssrc {ssrc_key}: {op_err}")
                    if ssrc_key in self._opus_decoders:
                        try:
                            pcm = self._opus_decoders[ssrc_key].decode(opus_bytes, fec=False)
                        except Exception:
                            self._opus_err_count += 1

            if not pcm or len(pcm) < 12:
                return

            # Ensure even byte count for int16 array
            if len(pcm) % 2 != 0:
                pcm = pcm[: len(pcm) - 1]

            # --- Downsample 48kHz stereo 16-bit -> 16kHz mono ---
            downsampled = b""
            peak_amp = 0
            rms_amp = 0
            try:
                import audioop
                mono48 = audioop.tomono(pcm, 2, 0.5, 0.5)
                rate_state = self._ratecv_states.get(ssrc)
                downsampled, new_state = audioop.ratecv(mono48, 2, 1, 48000, 16000, rate_state)
                if ssrc:
                    self._ratecv_states[ssrc] = new_state
                peak_amp = audioop.max(downsampled, 2)
                rms_amp = audioop.rms(downsampled, 2)
            except Exception:
                try:
                    # Pure-Python 3-tap boxcar anti-aliased 48kHz->16kHz decimation (Python 3.13+ without audioop)
                    pcm_array = array.array("h", pcm)
                    usable = (len(pcm_array) // 6) * 6
                    if usable < 6:
                        return
                    left_samples = pcm_array[0:usable:2]
                    right_samples = pcm_array[1:usable:2]
                    left_peak = max((abs(s) for s in left_samples), default=0)
                    right_peak = max((abs(s) for s in right_samples), default=0)
                    src = left_samples if left_peak >= right_peak else right_samples
                    averaged = array.array(
                        "h",
                        ((src[i] + src[i + 1] + src[i + 2]) // 3 for i in range(0, len(src) - 2, 3)),
                    )
                    if not averaged:
                        return
                    peak_amp = max(abs(s) for s in averaged)
                    rms_amp = int((sum(s * s for s in averaged) / len(averaged)) ** 0.5)
                    downsampled = averaged.tobytes()
                except Exception:
                    return

            if not downsampled:
                return

            if not self._first_hex:
                raw_lead = getattr(data.packet, "decrypted_data", None) if hasattr(data, "packet") else None
                hex_lead = raw_lead[:3].hex() if raw_lead else "pcm"
                self._first_hex = f"{hex_lead}(amp={peak_amp})"

            # --- Resolve speaker identity & write under buffer lock ---
            with self._buffer_lock:
                uid: Any = None
                name: str = "Unknown Speaker"

                if user and not getattr(user, "bot", False) and not (bot_id and user.id == bot_id):
                    uid = user.id
                    name = getattr(user, "display_name", str(user))
                    if ssrc:
                        self._ssrc_to_uid[ssrc] = uid
                elif ssrc:
                    if ssrc in self._ssrc_to_uid:
                        uid = self._ssrc_to_uid[ssrc]
                        name = self.speaker_names.get(uid, f"Speaker-{ssrc}")
                    else:
                        if vc:
                            resolved_id = getattr(vc, "_get_id_from_ssrc", lambda s: None)(ssrc)
                            if resolved_id:
                                if bot_id and resolved_id == bot_id:
                                    return
                                guild = getattr(vc, "guild", None)
                                member = guild.get_member(resolved_id) if guild else None
                                if member:
                                    if getattr(member, "bot", False):
                                        return
                                    uid = member.id
                                    name = member.display_name
                                else:
                                    uid = resolved_id
                                    name = f"User-{resolved_id}"
                                self._ssrc_to_uid[ssrc] = uid

                    if not uid:
                        uid = f"ssrc_{ssrc}"
                        name = f"Speaker-{ssrc}"
                else:
                    return

                # Merge any provisional ssrc_* buffer into resolved uid buffer
                if ssrc:
                    provisional_key = f"ssrc_{ssrc}"
                    if provisional_key in self.speaker_buffers and uid != provisional_key:
                        prev_audio = self.speaker_buffers.pop(provisional_key, bytearray())
                        self.speaker_names.pop(provisional_key, None)
                        self.speaker_chunks.pop(provisional_key, None)
                        prev_peak = self.speaker_peaks.pop(provisional_key, 0)
                        prev_speech = self.speaker_has_speech.pop(provisional_key, False)
                        if uid not in self.speaker_buffers:
                            self.speaker_buffers[uid] = bytearray()
                            self.speaker_names[uid] = name
                            self.speaker_chunks[uid] = 0
                        self.speaker_buffers[uid] = prev_audio + self.speaker_buffers[uid]
                        self.speaker_peaks[uid] = max(self.speaker_peaks.get(uid, 0), prev_peak)
                        self.speaker_has_speech[uid] = self.speaker_has_speech.get(uid, False) or prev_speech

                if uid not in self.speaker_buffers:
                    self.speaker_buffers[uid] = bytearray()
                    self.speaker_names[uid] = name
                    self.speaker_chunks[uid] = 0

                now = time.time()
                self.speaker_buffers[uid].extend(downsampled)
                self.speaker_chunks[uid] += 1
                self.speaker_peaks[uid] = max(self.speaker_peaks.get(uid, 0), peak_amp)
                if peak_amp >= 200 or rms_amp >= 50:
                    self.speaker_has_speech[uid] = True
                self.speaker_last_active[uid] = now
                if uid not in self.speaker_buffer_start:
                    self.speaker_buffer_start[uid] = now
                self.decoded_frames += 1
                self.total_pcm_bytes += len(downsampled)
        except Exception:
            return

    @staticmethod
    def _normalize_pcm(pcm_bytes: bytes, target_peak: int = 22000) -> bytes:
        """
        Automatic Gain Control (AGC) & Dynamic Peak Normalization.
        Amplifies soft, quiet voices safely while protecting against noise amplification & clipping.
        """
        if not pcm_bytes or len(pcm_bytes) < 4:
            return pcm_bytes

        try:
            samples = array.array("h", pcm_bytes)
            if not samples:
                return pcm_bytes

            max_amp = max(abs(s) for s in samples)
            # Below 150 is ambient electronic noise/hiss — do not amplify noise into fake speech
            if max_amp < 150:
                return pcm_bytes

            # If audio is already loud enough, do not over-boost
            if max_amp >= 20000:
                return pcm_bytes

            # Target peak around 22000 with a safe gain clamp of max 6.0x (prevents clipping & noise amplification)
            gain = min(6.0, float(target_peak) / float(max(max_amp, 1)))
            if gain <= 1.05:
                return pcm_bytes

            normalized = array.array(
                "h", (min(32767, max(-32768, int(s * gain))) for s in samples)
            )
            return normalized.tobytes()
        except Exception:
            return pcm_bytes

    def get_speaker_wav_chunks(self, user_id: Any, chunk_seconds: int = 30) -> list[io.BytesIO]:
        """Split a speaker's PCM buffer into WAV chunks (default 30s max each) with AGC normalization."""
        buf = self.speaker_buffers.get(user_id)
        if not buf or len(buf) < 16000 * 2 * 0.2:  # Less than 0.2 seconds of speech
            return []

        chunk_bytes = chunk_seconds * 16000 * 2
        chunks: list[io.BytesIO] = []

        for offset in range(0, len(buf), chunk_bytes):
            slice_data = bytes(buf[offset : offset + chunk_bytes])
            if len(slice_data) < 16000 * 2 * 0.2:
                # Append short remainder tail to the previous chunk so speech isn't clipped
                if chunks:
                    try:
                        prev_io = chunks[-1]
                        prev_io.seek(0)
                        with wave.open(prev_io, "rb") as r_wf:
                            prev_frames = r_wf.readframes(r_wf.getnframes())
                        norm_tail = self._normalize_pcm(slice_data)
                        combined_io = io.BytesIO()
                        with wave.open(combined_io, "wb") as w_wf:
                            w_wf.setnchannels(1)
                            w_wf.setsampwidth(2)
                            w_wf.setframerate(16000)
                            w_wf.writeframes(prev_frames + norm_tail)
                        combined_io.seek(0)
                        chunks[-1] = combined_io
                    except Exception as merge_err:
                        logger.debug(f"Slice combine notice: {merge_err}")
                continue

            # Apply AGC Normalization to amplify quiet/soft voices
            normalized_slice = self._normalize_pcm(slice_data)

            wav_io = io.BytesIO()
            with wave.open(wav_io, "wb") as wf:
                wf.setnchannels(1)  # Mono
                wf.setsampwidth(2)  # 16-bit
                wf.setframerate(16000)  # 16kHz
                wf.writeframes(normalized_slice)

            wav_io.seek(0)
            chunks.append(wav_io)

        return chunks

    def get_speaker_wav(self, user_id: Any) -> Optional[io.BytesIO]:
        """Convert a speaker's 16kHz mono PCM buffer into a single in-memory WAV buffer."""
        chunks = self.get_speaker_wav_chunks(user_id, chunk_seconds=600)
        return chunks[0] if chunks else None

    @staticmethod
    def pcm_to_normalized_wav(pcm_bytes: bytes) -> Optional[io.BytesIO]:
        """Convert raw 16kHz mono PCM bytes into an AGC-normalized in-memory WAV buffer."""
        if not pcm_bytes or len(pcm_bytes) < int(16000 * 2 * 0.2):
            return None
        try:
            normalized = MeetingAudioSink._normalize_pcm(pcm_bytes)
            wav_io = io.BytesIO()
            with wave.open(wav_io, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(normalized)
            wav_io.seek(0)
            return wav_io
        except Exception:
            return None

    @staticmethod
    def _pcm_peak_and_rms(pcm_bytes: bytes) -> tuple[int, int]:
        """Compute 16-bit PCM peak amplitude and true RMS with pure-Python fallback."""
        try:
            import audioop
            return audioop.max(pcm_bytes, 2), audioop.rms(pcm_bytes, 2)
        except Exception:
            arr = array.array("h", pcm_bytes)
            if not arr:
                return 0, 0
            peak = max(abs(s) for s in arr)
            rms = int((sum(s * s for s in arr) / len(arr)) ** 0.5)
            return peak, rms

    def pop_ready_speaker_chunks(
        self, max_chunk_duration: float = 25.0, pause_threshold: float = 1.8
    ) -> list[tuple[Any, str, bytes, float]]:
        """
        Extract PCM chunks ready for immediate real-time transcription:
        - Natural pause >= pause_threshold (default 1.8s for natural conversational pacing)
        - Or speaker talked continuously for >= max_chunk_duration
        - VAD Energy Gate: Validates chunk contains genuine speech energy.
          Drops background fan/mic hiss and silence chunks immediately to preserve API quotas.
        Returns list of (uid, speaker_name, pcm_bytes, chunk_start_time) and clears those bytes from RAM.
        """
        now = time.time()
        candidates: list[tuple[Any, str, bytes, float, bool]] = []
        min_bytes = int(16000 * 2 * 0.6)  # at least 0.6s of audio
        max_bytes = int(16000 * 2 * max_chunk_duration)

        with self._buffer_lock:
            for uid, buf in list(self.speaker_buffers.items()):
                buf_len = len(buf)
                if buf_len < min_bytes:
                    continue

                last_active = self.speaker_last_active.get(uid, now)
                silence_duration = now - last_active

                if silence_duration >= pause_threshold or buf_len >= max_bytes:
                    chunk_pcm = bytes(buf)
                    buf.clear()
                    has_speech = self.speaker_has_speech.pop(uid, False)
                    chunk_start = self.speaker_buffer_start.get(uid, last_active)
                    self.speaker_buffer_start[uid] = now
                    name = self.speaker_names.get(uid, f"Speaker-{uid}")
                    candidates.append((uid, name, chunk_pcm, chunk_start, has_speech))

        ready: list[tuple[Any, str, bytes, float]] = []
        for uid, name, chunk_pcm, chunk_start, has_speech in candidates:
            chunk_peak, chunk_rms = self._pcm_peak_and_rms(chunk_pcm)
            if not has_speech and (chunk_peak < 220 or chunk_rms < 50):
                continue
            ready.append((uid, name, chunk_pcm, chunk_start))

        return ready

    def flush_all_remaining_chunks(self) -> list[tuple[Any, str, bytes, float]]:
        """Flush any remaining buffered audio at meeting conclusion, filtering ambient silence."""
        now = time.time()
        candidates: list[tuple[Any, str, bytes, float, bool]] = []
        min_bytes = int(16000 * 2 * 0.4)
        with self._buffer_lock:
            for uid, buf in list(self.speaker_buffers.items()):
                if len(buf) >= min_bytes:
                    chunk_pcm = bytes(buf)
                    buf.clear()
                    has_speech = self.speaker_has_speech.pop(uid, False)
                    chunk_start = self.speaker_buffer_start.get(uid, self.speaker_last_active.get(uid, now))
                    name = self.speaker_names.get(uid, f"Speaker-{uid}")
                    candidates.append((uid, name, chunk_pcm, chunk_start, has_speech))
                else:
                    buf.clear()

        ready: list[tuple[Any, str, bytes, float]] = []
        for uid, name, chunk_pcm, chunk_start, has_speech in candidates:
            chunk_peak, chunk_rms = self._pcm_peak_and_rms(chunk_pcm)
            if has_speech or (chunk_peak >= 220 and chunk_rms >= 50):
                ready.append((uid, name, chunk_pcm, chunk_start))
        return ready

    def cleanup(self) -> None:
        """Called automatically by voice_recv AudioReader._stop background thread.
        DO NOT clear speaker_buffers, speaker_peaks, or _ssrc_to_uid here,
        as _process_meeting_completion requires them for transcription!
        """
        self._opus_decoders.clear()
        self._ratecv_states.clear()

    def destroy(self) -> None:
        """Explicitly clear memory buffers, peaks, and maps after transcription is complete."""
        with self._buffer_lock:
            self.speaker_buffers.clear()
            self.speaker_names.clear()
            self.speaker_chunks.clear()
            self.speaker_peaks.clear()
            self.speaker_last_active.clear()
            self.speaker_buffer_start.clear()
            self.speaker_has_speech.clear()
            self._ssrc_to_uid.clear()
            self._opus_decoders.clear()
            self._ratecv_states.clear()


@dataclass
class MeetingSession:
    """Active meeting recording session."""

    guild_id: int
    voice_channel_id: int
    text_channel_id: int
    host_id: int
    start_time: float
    voice_client: voice_recv.VoiceRecvClient
    sink: MeetingAudioSink
    is_processing: bool = False
    # Live rolling transcription & marathon meeting state
    transcript_timeline: list[tuple[float, str, str]] = field(default_factory=list)
    rolling_summaries: list[str] = field(default_factory=list)
    last_summarized_idx: int = 0
    pending_tasks: set[asyncio.Task] = field(default_factory=set)
    last_rolling_summary_time: float = 0.0
    monitor_task: Optional[asyncio.Task] = None
    is_scheduled: bool = False
    schedule_end_time: str = ""
    failed_chunks: list[tuple[float, Any, str, bytes]] = field(default_factory=list)


class MeetingCog(commands.Cog, name="Meeting"):
    """
    Intelligent Autonomous Voice Meeting Recording & Executive Summarization Engine.
    Records multi-speaker meetings silently, transcribes audio via Groq Whisper,
    and extracts executive action items and decisions via Gemini Intelligence.
    """

    category: str = "Meeting"

    def __init__(self, bot: KyroBot) -> None:
        self.bot = bot
        self.repo: MeetingRepository = MeetingRepository(bot.db)
        # guild_id -> MeetingSession
        self._sessions: dict[int, MeetingSession] = {}
        # guild_id -> in-flight connection semaphore
        self._connecting_guilds: set[int] = set()
        # Rate-limit guard: max 2 concurrent ASR transcription requests across all live chunks
        self._asr_sem = asyncio.Semaphore(2)
        self.schedule_monitor_loop.start()

    def cog_unload(self) -> None:
        """Clean up all active recording sessions when unloading cog."""
        if hasattr(self, "schedule_monitor_loop") and self.schedule_monitor_loop.is_running():
            self.schedule_monitor_loop.cancel()
        self._connecting_guilds.clear()
        for s in list(self._sessions.values()):
            try:
                if s.monitor_task and not s.monitor_task.done():
                    s.monitor_task.cancel()
                for t in s.pending_tasks:
                    if not t.done():
                        t.cancel()
                s.voice_client.stop_listening()
                create_tracked_task(s.voice_client.disconnect(force=True), name="meeting_unload_disconnect")
                s.sink.destroy()
            except Exception as unload_err:
                logger.debug(f"Meeting unload session cleanup error: {unload_err}")
        self._sessions.clear()

    # ------------------ SCHEDULE HELPERS & LOOP ------------------

    @tasks.loop(seconds=30)
    async def schedule_monitor_loop(self) -> None:
        """Periodically check active scheduled meetings and wrap up if end time passed."""
        now_ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
        curr_hm = now_ist.strftime("%H:%M")

        for guild_id, session in list(self._sessions.items()):
            if getattr(session, "is_scheduled", False) and not session.is_processing:
                sched_end_dt = getattr(session, "schedule_end_dt", None)
                sched_end = getattr(session, "schedule_end_time", "")
                ended = (now_ist >= sched_end_dt) if sched_end_dt is not None else bool(sched_end and curr_hm >= sched_end)
                if ended:
                    logger.info(f"Guild {guild_id}: Scheduled meeting end time {sched_end} reached. Wrapping up...")
                    active_s = self._sessions.pop(guild_id, None)
                    if active_s:
                        try:
                            active_s.voice_client.stop_listening()
                            await asyncio.wait_for(active_s.voice_client.disconnect(force=True), timeout=2.0)
                            active_s.voice_client.cleanup()
                        except Exception as sched_disc_err:
                            logger.debug(f"Scheduled meeting disconnect notice: {sched_disc_err}")
                        try:
                            guild = self.bot.get_guild(guild_id)
                            if guild:
                                await guild.change_voice_state(channel=None)
                        except Exception as sched_vs_err:
                            logger.debug(f"Scheduled meeting voice state clear notice: {sched_vs_err}")
                        create_tracked_task(self._process_meeting_completion(active_s), name="meeting_sched_completion")

    @schedule_monitor_loop.before_loop
    async def before_schedule_monitor_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _check_schedule_auto_join(
        self, guild: discord.Guild, member: discord.Member, channel: discord.VoiceChannel
    ) -> None:
        """Evaluate if member joined a scheduled voice channel within active time window."""
        try:
            schedules = await self.repo.get_schedules(guild.id)
            if not schedules:
                return

            now_ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
            curr_hm = now_ist.strftime("%H:%M")

            for sch in schedules:
                if sch.get("voice_channel_id") == channel.id and sch.get("enabled", True):
                    s_time = sch["start_time"]
                    e_time = sch["end_time"]
                    in_window = (s_time <= curr_hm < e_time) if s_time < e_time else (curr_hm >= s_time or curr_hm < e_time)
                    if in_window:
                        non_bots = [m for m in channel.members if not m.bot]
                        if len(non_bots) >= 1:
                            await self._start_scheduled_meeting(guild, channel, sch)
                            break
        except Exception as err:
            logger.debug(f"Guild {guild.id}: error in _check_schedule_auto_join: {err}")

    async def _start_scheduled_meeting(
        self, guild: discord.Guild, vc: discord.VoiceChannel, schedule: dict[str, Any]
    ) -> None:
        """Autonomous auto-join for scheduled voice meetings."""
        if guild.id in self._sessions or guild.id in self._connecting_guilds:
            return

        settings = await self._get_meeting_settings(guild.id)
        if not settings.get("enabled", True):
            return

        # Check Lavalink music playback
        try:
            music_cog = self.bot.get_cog("Music")
            if music_cog and hasattr(music_cog, "controller"):
                m_player = music_cog.controller.get_player(guild.id)
                if m_player and (m_player.is_playing or len(m_player.queue) > 0):
                    logger.info(f"Guild {guild.id}: Skipping scheduled meeting because music is active.")
                    return
        except Exception as music_chk_err:
            logger.debug(f"Music cog active check notice: {music_chk_err}")

        me = guild.me
        if not vc.permissions_for(me).connect:
            logger.warning(f"Guild {guild.id}: Cannot auto-join scheduled meeting: missing connect permission in {vc.name}.")
            return

        self._connecting_guilds.add(guild.id)
        voice_client: Optional[voice_recv.VoiceRecvClient] = None
        try:
            voice_client = await vc.connect(cls=voice_recv.VoiceRecvClient, timeout=15.0, reconnect=True)

            # Wait up to 5.0s for initial voice gateway secret_key
            for _ in range(50):
                if voice_client.is_connected() and getattr(voice_client, "secret_key", None):
                    break
                await asyncio.sleep(0.1)

            if not (voice_client.is_connected() and getattr(voice_client, "secret_key", None)):
                try:
                    await voice_client.disconnect(force=True)
                except Exception as disc_err:
                    logger.debug(f"Auto-join pre-emptive disconnect notice: {disc_err}")
                return

            # Proactively ensure DAVE session is initialized if DAVE is active
            conn = getattr(voice_client, "_connection", None)
            for _ in range(25):
                dave_ver = getattr(conn, "dave_protocol_version", 0) if conn else 0
                dave = getattr(conn, "dave_session", None) if conn else None
                if conn and dave_ver > 0 and dave is None:
                    try:
                        await conn.reinit_dave_session()
                        break
                    except Exception as dave_init_err:
                        logger.debug(f"DAVE session reinit notice: {dave_init_err}")
                if dave is not None:
                    break
                await asyncio.sleep(0.1)

            sink = MeetingAudioSink(noise_gate=0)
            sink._voice_client = voice_client
            if conn:
                conn._kyro_sink = sink
            voice_client.listen(sink)

            try:
                sock_reader = getattr(voice_client._connection, "_socket_reader", None)
                if sock_reader:
                    sock_reader.resume()
            except Exception as sock_res_err:
                logger.debug(f"SocketReader resume notice: {sock_res_err}")

            try:
                if hasattr(voice_client, "ws") and voice_client.ws:
                    await voice_client.ws.speak(discord.gateway.SpeakingState.voice)
                    for _ in range(5):
                        voice_client.send_audio_packet(b"\xf8\xff\xfe", encode=False)
                        await asyncio.sleep(0.02)
                    await voice_client.ws.speak(discord.gateway.SpeakingState.none)
            except Exception as speak_err:
                logger.debug(f"Speaking state prime notice: {speak_err}")

            text_ch_id = settings.get("channel_id")
            report_ch: Optional[discord.TextChannel] = None
            if text_ch_id:
                ch = guild.get_channel(text_ch_id)
                if isinstance(ch, discord.TextChannel):
                    report_ch = ch
            if not report_ch:
                report_ch = guild.system_channel or next(
                    (c for c in guild.text_channels if c.permissions_for(me).send_messages), None
                )

            new_session = MeetingSession(
                guild_id=guild.id,
                voice_channel_id=vc.id,
                text_channel_id=report_ch.id if report_ch else 0,
                host_id=schedule.get("created_by") or (self.bot.user.id if self.bot.user else 0),
                start_time=time.time(),
                voice_client=voice_client,
                sink=sink,
            )
            setattr(new_session, "is_scheduled", True)
            setattr(new_session, "schedule_end_time", schedule["end_time"])
            try:
                now_ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
                s_h, s_m = map(int, str(schedule["start_time"]).split(":"))
                e_h, e_m = map(int, str(schedule["end_time"]).split(":"))
                end_dt = now_ist.replace(hour=e_h, minute=e_m, second=0, microsecond=0)
                if (e_h, e_m) <= (s_h, s_m) and (now_ist.hour, now_ist.minute) >= (s_h, s_m):
                    end_dt += timedelta(days=1)
                elif end_dt <= now_ist:
                    end_dt += timedelta(days=1)
                setattr(new_session, "schedule_end_dt", end_dt)
            except Exception as dt_err:
                logger.debug(f"Guild {guild.id}: schedule_end_dt parse notice: {dt_err}")
            new_session.monitor_task = asyncio.create_task(self._live_session_monitor(new_session))
            self._sessions[guild.id] = new_session

            if report_ch:
                container = KyroContainer(accent_color=None)
                container.add_text("## Automated Meeting Started")
                container.add_separator(divider=True)
                lines = [
                    f"> • **Voice Channel:** {vc.mention}",
                    f"> • **Schedule Window:** `{schedule['start_time']}` – `{schedule['end_time']}` (IST)",
                    "> • **Status:** `Recording & Transcription Active`",
                ]
                container.add_section(content="\n".join(lines))
                container.add_separator(divider=True)
                container.add_text("-# Triggered automatically because members joined during scheduled window.")
                await send_container_response(report_ch, container)

        except Exception as e:
            logger.error(f"Guild {guild.id}: Scheduled meeting join error: {e}", exc_info=True)
            if voice_client:
                try:
                    await voice_client.disconnect(force=True)
                except Exception as disc_err:
                    logger.debug(f"Scheduled meeting voice disconnect notice: {disc_err}")
        finally:
            self._connecting_guilds.discard(guild.id)

    # ------------------ SETTINGS HELPERS ------------------

    async def _get_meeting_settings(self, guild_id: int) -> dict[str, Any]:
        """Fetch guild meeting configuration from database via repository."""
        row = await self.repo.get_settings(guild_id)
        if row:
            modules_raw = row.get("modules") or ""
            modules_set = {m.strip() for m in modules_raw.split(",") if m.strip()}
            if not modules_set:
                modules_set = {"summary", "decisions", "action_items", "topics", "auto_leave"}
            return {
                "enabled": bool(row.get("enabled", True)),
                "channel_id": row.get("channel_id"),
                "privacy_mode": row.get("privacy_mode", "locked"),
                "modules": modules_set,
            }
        return {
            "enabled": True,
            "channel_id": None,
            "privacy_mode": "locked",
            "modules": {"summary", "decisions", "action_items", "topics", "auto_leave"},
        }

    # ------------------ CORE AI TRANSCRIPTION & SUMMARIZATION ------------------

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

    # ------------------ REAL-TIME LIVE ROLLING TRANSCRIPTION ------------------

    async def _live_session_monitor(self, session: MeetingSession) -> None:
        """Background monitor: checks speaker pauses every 0.8s, dispatches live transcription
        with capture-time timestamps, and manages rolling 10-minute mini-summaries.
        """
        session.last_rolling_summary_time = time.time()
        try:
            while session.guild_id in self._sessions and not session.is_processing:
                await asyncio.sleep(0.8)

                # 1. Pop ready audio chunks from sink (paused >= 1.8s or reached 25s) with VAD energy check
                ready_chunks = session.sink.pop_ready_speaker_chunks(max_chunk_duration=25.0, pause_threshold=1.8)
                for uid, name, pcm_bytes, chunk_start in ready_chunks:
                    wav_io = MeetingAudioSink.pcm_to_normalized_wav(pcm_bytes)
                    if wav_io:
                        capture_ts = max(0.0, chunk_start - session.start_time)
                        task = asyncio.create_task(
                            self._process_live_chunk(
                                session, uid, name, wav_io, capture_ts=capture_ts, pcm_bytes=pcm_bytes
                            )
                        )
                        session.pending_tasks.add(task)
                        task.add_done_callback(session.pending_tasks.discard)

                # 2. DAVE self-healing: If encrypted packets are actively arriving but 100% failing,
                # re-trigger DAVE key package negotiation to unfreeze desynced MLS session
                sink = session.sink
                fail_cnt = getattr(sink, "_dave_fail", 0)
                succ_cnt = getattr(sink, "_dave_succ", 0)
                if fail_cnt >= 50 and succ_cnt == 0:
                    last_heal = getattr(session, "_last_dave_heal_time", 0.0)
                    now_ts = time.time()
                    if now_ts - last_heal >= 15.0:
                        session._last_dave_heal_time = now_ts
                        vc = getattr(session, "voice_client", None)
                        conn = getattr(vc, "_connection", None) if vc else None
                        dave_ver = getattr(conn, "dave_protocol_version", 0) if conn else 0
                        dave = getattr(conn, "dave_session", None) if conn else None
                        if conn and dave_ver > 0 and not getattr(dave, "ready", False):
                            logger.warning(
                                f"Guild {session.guild_id}: DAVE decryption failing ({fail_cnt} dropped pkts, 0 succ). "
                                f"Attempting proactive MLS reinit..."
                            )
                            try:
                                await conn.reinit_dave_session()
                            except Exception as _he:
                                logger.warning(f"DAVE self-heal reinit failed: {_he}")

                # 3. Rolling mini-summary check (every 10 minutes)
                now = time.time()
                if now - session.last_rolling_summary_time >= 600.0:
                    session.last_rolling_summary_time = now
                    rolling_task = asyncio.create_task(self._trigger_rolling_summary(session))
                    session.pending_tasks.add(rolling_task)
                    rolling_task.add_done_callback(session.pending_tasks.discard)
        except asyncio.CancelledError:
            logger.debug("Live session monitor task cancelled normally.")
        except Exception as e:
            logger.debug(f"Notice in live session monitor: {e}")

    async def _process_live_chunk(
        self,
        session: MeetingSession,
        uid: Any,
        name: str,
        wav_io: io.BytesIO,
        *,
        capture_ts: Optional[float] = None,
        pcm_bytes: Optional[bytes] = None,
    ) -> None:
        """Transcribe an isolated live chunk with concurrency guard and record at capture timestamp."""
        ts_offset = capture_ts if capture_ts is not None else max(0.0, time.time() - session.start_time)
        try:
            async with self._asr_sem:
                text, had_transient_error = await self._transcribe_audio_with_status(wav_io)
            if text and len(text.strip()) >= 2 and not self._is_phantom_speech(text):
                session.transcript_timeline.append((ts_offset, name, text.strip()))
                logger.debug(f"Live transcribed [{name} at {int(ts_offset)}s]: {text.strip()[:60]}")
            elif had_transient_error and pcm_bytes and len(session.failed_chunks) < 20:
                session.failed_chunks.append((ts_offset, uid, name, pcm_bytes))
        except Exception as e:
            if pcm_bytes and len(session.failed_chunks) < 20:
                session.failed_chunks.append((ts_offset, uid, name, pcm_bytes))
            logger.debug(f"Error in live chunk transcription: {e}")
        finally:
            try:
                wav_io.close()
            except Exception as close_err:
                logger.debug(f"wav_io close notice: {close_err}")

    async def _trigger_rolling_summary(self, session: MeetingSession) -> None:
        """Condense recent conversation into a rolling mini-summary during marathon meetings (1hr+)."""
        current_len = len(session.transcript_timeline)
        if current_len - session.last_summarized_idx < 6:
            return

        # Snapshot slice before API call; only advance last_summarized_idx once synthesis succeeds
        session.transcript_timeline.sort(key=lambda x: x[0])
        new_items = session.transcript_timeline[session.last_summarized_idx:current_len]

        recent_lines = [f"{s_name}: {s_txt}" for _, s_name, s_txt in new_items]
        recent_text = "\n".join(recent_lines)
        if not recent_text.strip():
            session.last_summarized_idx = current_len
            return

        mins_elapsed = int((time.time() - session.start_time) // 60)
        prompt = (
            "You are the Meeting Intelligence Assistant for Kyro Discord Bot.\n"
            f"Summarize the following conversation segment of a Discord voice meeting (around minute {mins_elapsed}) into 3-5 concise, factual bullet points.\n"
            "Capture key discussion points, speaker positions, and decisions in natural Romanized Hinglish/English without inventing details.\n\n"
            f"Transcript Segment:\n{recent_text[:25000]}"
        )

        summary_text = ""

        # Tier 1: Google Gemini (Multilingual accuracy & context retention)
        gemini_key = self._get_gemini_key()
        if gemini_key:
            async with aiohttp.ClientSession() as aio_s:
                for g_model in GEMINI_AUDIO_MODELS:
                    try:
                        g_payload = {
                            "contents": [{"parts": [{"text": prompt}]}],
                            "generationConfig": {"temperature": 0.2},
                        }
                        g_url = f"https://generativelanguage.googleapis.com/v1beta/models/{g_model}:generateContent"
                        async with aio_s.post(
                            g_url,
                            headers={"Content-Type": "application/json", "x-goog-api-key": gemini_key},
                            json=g_payload,
                            timeout=aiohttp.ClientTimeout(total=20.0),
                        ) as resp:
                            if resp.status == 200:
                                g_data = await resp.json()
                                candidates = g_data.get("candidates") or []
                                parts = candidates[0].get("content", {}).get("parts") or [] if candidates else []
                                summary_text = parts[0].get("text", "").strip() if parts else ""
                                if summary_text:
                                    break
                    except Exception as e:
                        logger.debug(f"Notice generating Gemini rolling mini-summary ({g_model}): {e}")

        # Tier 2: Groq Fallback
        if not summary_text:
            groq_key = os.getenv("GROQ_API_KEY", "").strip()
            if groq_key:
                async with aiohttp.ClientSession() as aio_s:
                    for gm in GROQ_INTELLIGENCE_MODELS:
                        try:
                            payload = {
                                "model": gm,
                                "messages": [{"role": "user", "content": prompt}],
                                "temperature": 0.2,
                            }
                            headers = {
                                "Content-Type": "application/json",
                                "Authorization": f"Bearer {groq_key}",
                                "User-Agent": "KyroMeetingAssistant/1.0",
                            }
                            async with aio_s.post(
                                "https://api.groq.com/openai/v1/chat/completions",
                                json=payload,
                                headers=headers,
                                timeout=aiohttp.ClientTimeout(total=15.0),
                            ) as resp:
                                if resp.status == 200:
                                    data = await resp.json()
                                    choices = data.get("choices") or []
                                    if choices:
                                        summary_text = choices[0].get("message", {}).get("content", "").strip()
                                        if summary_text:
                                            break
                        except Exception as e:
                            logger.debug(f"Notice generating rolling mini-summary ({gm}): {e}")

        if summary_text:
            session.last_summarized_idx = current_len
            session.rolling_summaries.append(f"**Phase (~{mins_elapsed}m):**\n{summary_text}")
            logger.info(f"Guild {session.guild_id}: Generated rolling 10-minute mini-summary at ~{mins_elapsed}m.")

    async def _process_meeting_completion(self, session: MeetingSession) -> None:
        """Asynchronously process audio, transcribe per speaker, generate summary, and post card."""
        guild = self.bot.get_guild(session.guild_id)
        if not guild:
            return

        settings = await self._get_meeting_settings(guild.id)
        configured_ch_id = settings.get("channel_id")

        # Resolve destination channel: prefer configured meeting feed channel, fallback to invoker's channel
        target_ch: discord.TextChannel | None = None
        if configured_ch_id:
            ch_candidate = guild.get_channel(configured_ch_id)
            if isinstance(ch_candidate, discord.TextChannel):
                target_ch = ch_candidate

        if not target_ch:
            ch_fallback = guild.get_channel(session.text_channel_id)
            if isinstance(ch_fallback, discord.TextChannel):
                target_ch = ch_fallback

        if not target_ch:
            target_ch, _ = await ensure_meeting_channel(
                self.bot, guild, self.bot.user, privacy_mode=settings.get("privacy_mode", "locked")
            )

        duration = int(time.time() - session.start_time)
        duration_fmt = f"{duration // 60}m {duration % 60}s"

        session.is_processing = True
        if session.monitor_task and not session.monitor_task.done():
            session.monitor_task.cancel()

        sink = session.sink

        # Final pass: attempt resolving any remaining provisional ssrc speakers
        vc = session.voice_client
        if vc:
            for ssrc, uid in list(sink._ssrc_to_uid.items()):
                prov_key = f"ssrc_{ssrc}"
                if prov_key in sink.speaker_buffers:
                    prev_buf = sink.speaker_buffers.pop(prov_key, bytearray())
                    sink.speaker_names.pop(prov_key, None)
                    sink.speaker_chunks.pop(prov_key, None)
                    prev_peak = sink.speaker_peaks.pop(prov_key, 0)
                    prev_speech = sink.speaker_has_speech.pop(prov_key, False)
                    if uid not in sink.speaker_buffers:
                        m = guild.get_member(uid)
                        sink.speaker_buffers[uid] = bytearray()
                        sink.speaker_names[uid] = m.display_name if m else f"User-{uid}"
                        sink.speaker_chunks[uid] = 0
                    sink.speaker_buffers[uid] = prev_buf + sink.speaker_buffers[uid]
                    sink.speaker_peaks[uid] = max(sink.speaker_peaks.get(uid, 0), prev_peak)
                    sink.speaker_has_speech[uid] = sink.speaker_has_speech.get(uid, False) or prev_speech

        # Flush any remaining audio chunks from sink
        remaining = sink.flush_all_remaining_chunks()
        for uid, name, pcm_bytes, chunk_start in remaining:
            wav_io = MeetingAudioSink.pcm_to_normalized_wav(pcm_bytes)
            if wav_io:
                capture_ts = max(0.0, chunk_start - session.start_time)
                t = asyncio.create_task(
                    self._process_live_chunk(session, uid, name, wav_io, capture_ts=capture_ts, pcm_bytes=pcm_bytes)
                )
                session.pending_tasks.add(t)
                t.add_done_callback(session.pending_tasks.discard)

        # Await pending live transcription tasks (25s timeout to capture final words)
        tasks_to_wait = [t for t in list(session.pending_tasks) if not t.done()]
        if tasks_to_wait:
            try:
                await asyncio.wait(tasks_to_wait, timeout=25.0)
            except Exception as wait_err:
                logger.debug(f"Pending tasks wait notice: {wait_err}")

        # Retry chunks that failed due to transient ASR API errors/rate limits
        if session.failed_chunks:
            retry_batch = list(session.failed_chunks[:6])
            session.failed_chunks.clear()

            async def _retry_failed_chunk(ts_off: float, uid: Any, s_name: str, pcm_data: bytes) -> None:
                wav_retry = MeetingAudioSink.pcm_to_normalized_wav(pcm_data)
                if wav_retry:
                    await self._process_live_chunk(session, uid, s_name, wav_retry, capture_ts=ts_off)

            await asyncio.gather(
                *[_retry_failed_chunk(ts_off, uid, s_name, pcm_data) for ts_off, uid, s_name, pcm_data in retry_batch],
                return_exceptions=True,
            )

        # 1. Clean, sort chronologically, and coalesce adjacent speaker turns
        coalesced_timeline = clean_and_coalesce_timeline(
            session.transcript_timeline,
            self._is_phantom_speech,
            self._merge_overlapping_texts,
        )
        speaker_transcripts = build_speaker_transcripts(coalesced_timeline)

        # 2. Safety fallback: if live timeline had 0 results, fall back to buffer batch processing
        if not speaker_transcripts:
            sem = asyncio.Semaphore(2)

            async def _transcribe_chunk_safe(ch: io.BytesIO) -> str:
                async with sem:
                    return await self._transcribe_audio(ch)

            all_uids = set(sink.speaker_names.keys()) | set(sink.speaker_buffers.keys())
            for uid in all_uids:
                name = sink.speaker_names.get(uid, f"Speaker-{uid}")
                chunks = await asyncio.to_thread(sink.get_speaker_wav_chunks, uid, 30)
                if not chunks:
                    continue

                base_ts = max(0.0, sink.speaker_buffer_start.get(uid, session.start_time) - session.start_time)
                chunk_results = await asyncio.gather(*[_transcribe_chunk_safe(ch) for ch in chunks], return_exceptions=True)
                speaker_texts: list[str] = []
                for idx_c, txt in enumerate(chunk_results):
                    if isinstance(txt, str) and txt.strip() and not self._is_phantom_speech(txt):
                        clean_txt = txt.strip()
                        speaker_texts.append(clean_txt)
                        coalesced_timeline.append((base_ts + idx_c * 30.0, name, clean_txt))

                full_speaker_text = " ".join(speaker_texts).strip()
                if full_speaker_text and len(full_speaker_text) >= 2 and not self._is_phantom_speech(full_speaker_text):
                    speaker_transcripts.append((name, full_speaker_text))

            if coalesced_timeline:
                coalesced_timeline = clean_and_coalesce_timeline(
                    coalesced_timeline,
                    self._is_phantom_speech,
                    self._merge_overlapping_texts,
                )

        # Peak mic amplitude calculation (direct O(1) from live speaker_peaks with thread fallback)
        max_level = max(sink.speaker_peaks.values(), default=0)
        if max_level == 0:
            def _calc_max_amplitude(bufs: list[bytes]) -> int:
                peak = 0
                for b in bufs:
                    if b:
                        try:
                            arr = array.array("h", b)
                            if arr:
                                peak = max(peak, max(abs(s) for s in arr))
                        except Exception as arr_err:
                            logger.debug(f"Peak amplitude calculation notice: {arr_err}")
                return peak

            raw_buffers_copy = [bytes(b) for b in sink.speaker_buffers.values() if b]
            if raw_buffers_copy:
                max_level = await asyncio.to_thread(_calc_max_amplitude, raw_buffers_copy)

        captured_packets = getattr(sink, "packet_count", 0)
        decoded_frames = getattr(sink, "decoded_frames", 0)
        silence_pkts = getattr(sink, "_silence_pkts", 0)
        dave_succ = getattr(sink, "_dave_succ", 0)
        dave_fail = getattr(sink, "_dave_fail", 0)
        dave_pass = getattr(sink, "_dave_pass", 0)
        last_dave_err = getattr(sink, "_last_dave_err", "none")
        first_hex = getattr(sink, "_first_hex", "empty")
        min_p = getattr(sink, "_min_payload_len", 0) if getattr(sink, "_min_payload_len", 999999) != 999999 else 0
        max_p = getattr(sink, "_max_payload_len", 0)
        len_info = f"{min_p}..{max_p}"
        ssrc_details = []
        for s, c in getattr(sink, "_ssrc_counts", {}).items():
            u_name = "unknown"
            if s in getattr(sink, "_ssrc_to_uid", {}):
                uid = sink._ssrc_to_uid[s]
                u_name = sink.speaker_names.get(uid, str(uid))
            ssrc_details.append(f"{s}->{u_name}:{c}")
        ssrc_summary = ", ".join(ssrc_details) if ssrc_details else "none"
        dot = self.bot.custom_emojis.get("heart_dot", "•")

        if not speaker_transcripts:
            if target_ch:
                c = KyroContainer(accent_color=None)
                c.add_section(
                    content="**Kyro Meeting Intelligence**\n> *Session ended without audible speech.*"
                )
                c.add_separator(divider=True)
                vc_conn = getattr(session.voice_client, "_connection", None) if session and session.voice_client else None
                dave_ver = getattr(vc_conn, "dave_protocol_version", 0) if vc_conn else 0
                dave_sess = getattr(vc_conn, "dave_session", None) if vc_conn else None
                dave_ready = getattr(dave_sess, "ready", False) if dave_sess else False
                events = getattr(sink, "_dave_events", [])
                ev_str = f", ev=[{', '.join(events[-6:])}]" if events else ""
                st_val = getattr(dave_sess, "status", None)
                st_str = f", st={getattr(st_val, 'name', str(st_val))}" if st_val is not None else ""
                if captured_packets == 0:
                    diag_msg = "No voice packets received from Discord (all members were muted or channel was silent)."
                elif decoded_frames == 0:
                    diag_msg = f"Received {captured_packets} packets (silence={silence_pkts}, fail={dave_fail}), but frames were dropped (DAVE v{dave_ver} [ready={dave_ready}{st_str}], err={last_dave_err[:35]}{ev_str})."
                else:
                    detail = getattr(self, "_last_transcribe_diag", None)
                    if not detail:
                        detail = "No human speech recognized"
                    opus_errs = getattr(sink, "_opus_err_count", 0)
                    dave_info = f"v{dave_ver} [ready={dave_ready}{st_str}, succ={dave_succ}, fail={dave_fail}, pass={dave_pass}, sil={silence_pkts}, opus_err={opus_errs}{ev_str}]"
                    diag_msg = f"Captured {captured_packets} pkts (Decoded: {decoded_frames}, DAVE {dave_info}, SSRC: [{ssrc_summary}], hex: {first_hex}, payload: {len_info}, peak amp: {max_level}/32767). Engine: `{detail}`."
                c.add_text(
                    f"> {dot} **Duration:** `{duration_fmt}`\n"
                    f"> {dot} **Status:** `No Speech Detected`\n"
                    f"> {dot} **Audio Packets Captured:** `{captured_packets}` (Decoded: `{decoded_frames}`)\n"
                    f"> {dot} **Notice:** {diag_msg}"
                )
                c.add_separator(divider=True)
                c.add_text(f"-# Kyro Voice Intelligence • <t:{int(time.time())}:f>")
                await send_container_response(target_ch, c)
            try:
                sink.destroy()
            except Exception as dest_err:
                logger.debug(f"Sink destroy notice: {dest_err}")
            return

        # Resolve host member display name
        host_member = guild.get_member(session.host_id)
        if not host_member:
            try:
                host_member = await guild.fetch_member(session.host_id)
            except Exception:
                host_member = None
        host_name = host_member.display_name if host_member else f"User-{session.host_id}"
        all_speakers = [s[0] for s in speaker_transcripts]

        # 1. Build formatted chronological dialogue lines [MM:SS] Speaker: Text
        chronological_transcript = format_chronological_transcript(coalesced_timeline)

        # 2. Build comprehensive input for AI (Never drop the verbatim conversation!)
        if session.rolling_summaries:
            milestones = "\n\n".join(session.rolling_summaries)
            combined_text = (
                f"=== MEETING PHASES & MILESTONES ===\n{milestones}\n\n"
                f"=== FULL CHRONOLOGICAL CONVERSATION ===\n{chronological_transcript}"
            )
        elif chronological_transcript:
            combined_text = chronological_transcript
        else:
            combined_text = "\n".join([f"{name}: {text}" for name, text in speaker_transcripts])

        # 3. Generate Deep Meeting Intelligence via Gemini / Groq
        intel = await self._generate_meeting_intelligence(
            combined_text, duration_seconds=duration, host_name=host_name, all_speakers=all_speakers
        )

        # Persist session to database via repository
        try:
            await self.repo.save_session(
                session.guild_id,
                session.voice_channel_id,
                session.host_id,
                duration,
                len(speaker_transcripts),
                intel["summary"],
                intel["decisions"],
                intel["action_items"],
            )
        except Exception as e:
            logger.debug(f"Notice saving meeting session to db: {e}")

        # Post redesigned Components V2 card and Verbatim Transcript to target channel
        if target_ch:
            vc = guild.get_channel(session.voice_channel_id)
            vc_name = vc.name if vc else "Voice Channel"
            enabled_modules = settings.get("modules", set())

            dot = self.bot.custom_emojis.get("heart_dot", "•")
            arrow = self.bot.custom_emojis.get("white_arrow", "›")
            file_icon = self.bot.custom_emojis.get("icons_file", "📝")

            topics_line = f" — **Topics:** `{intel['topics']}`" if "topics" in enabled_modules and intel.get("topics") else ""
            header_txt = (
                f"**Kyro Meeting Intelligence**\n"
                f"> Executive meeting briefing, strategic decisions & task matrix for **{vc_name}**."
            )
            meta_txt = (
                f"> {dot} **Room:** `{vc_name}` — **Duration:** `{duration_fmt}`\n"
                f"> {dot} **Speakers ({len(speaker_transcripts)}):** `{', '.join(s[0] for s in speaker_transcripts[:8])}`{topics_line}"
            )
            footer_txt = (
                f"-# Recorded by Kyro Voice Intelligence • <t:{int(time.time())}:f>\n"
                f"-# {file_icon} Full verbatim transcript is attached below."
            )
            fixed_chars = len(header_txt) + len(meta_txt) + len(footer_txt) + 140
            fitted = fit_meeting_card_sections(
                intel["summary"],
                intel["decisions"],
                intel["action_items"],
                enabled_modules,
                fixed_overhead=fixed_chars,
                total_limit=3900,
            )

            container = KyroContainer(accent_color=None)
            container.add_section(content=header_txt)
            container.add_separator(divider=True)
            container.add_text(meta_txt)
            container.add_separator(divider=True)

            # Summary section
            if "summary" in enabled_modules:
                summary_raw = fitted["summary"]
                summary_paras = [p.strip() for p in summary_raw.split("\n\n") if p.strip()]
                clean_paras = []
                for p in summary_paras:
                    clean = p.lstrip("›•- ").strip()
                    if clean:
                        clean_paras.append(f"{arrow} {clean}")
                formatted_summary = "\n\n".join(clean_paras) if clean_paras else f"{arrow} {summary_raw}"
                container.add_text(
                    f"**Executive Briefing:**\n"
                    f"{formatted_summary}"
                )
                container.add_separator(divider=True)

            # Decisions
            if "decisions" in enabled_modules:
                container.add_text(
                    f"**Key Decisions & Consensus:**\n"
                    f"{fitted['decisions']}"
                )
                container.add_separator(divider=True)

            # Action Items
            if "action_items" in enabled_modules:
                container.add_text(
                    f"**Action Items & Ownership:**\n"
                    f"{fitted['action_items']}"
                )
                container.add_separator(divider=True)

            container.add_text(footer_txt)

            # Generate downloadable Markdown transcript document
            speaker_list_str = ", ".join(f"`{s[0]}`" for s in speaker_transcripts)
            transcript_content = (
                f"# Kyro Meeting Intelligence — Verbatim Transcript\n\n"
                f"| Attribute | Details |\n"
                f"| :--- | :--- |\n"
                f"| **Server** | {guild.name} (`{guild.id}`) |\n"
                f"| **Voice Channel** | {vc_name} (`{session.voice_channel_id}`) |\n"
                f"| **Meeting Host** | `{host_name}` |\n"
                f"| **Duration** | {duration_fmt} ({duration}s) |\n"
                f"| **Recorded At** | <t:{int(session.start_time)}:F> |\n"
                f"| **Speakers** | {speaker_list_str} |\n"
                f"| **Topics** | {intel.get('topics', 'General VC')} |\n\n"
                f"---\n\n"
                f"## 1. Executive Briefing\n\n"
                f"{intel['summary']}\n\n"
                f"---\n\n"
                f"## 2. Key Decisions & Consensus\n\n"
                f"{intel['decisions']}\n\n"
                f"---\n\n"
                f"## 3. Action Items & Ownership\n\n"
                f"{intel['action_items']}\n\n"
                f"---\n\n"
                f"## 4. Full Verbatim Chronological Transcript\n\n"
                f"```text\n"
                f"{chronological_transcript if chronological_transcript else 'No speech timeline captured.'}\n"
                f"```\n"
            )

            file_bytes = io.BytesIO(transcript_content.encode("utf-8"))
            filename = f"kyro_meeting_{session.guild_id}_{int(time.time())}.md"
            transcript_file = discord.File(fp=file_bytes, filename=filename)

            try:
                await send_container_response(target_ch, container, file=transcript_file)
            except Exception as e:
                logger.error(f"Error dispatching meeting container with file: {e}", exc_info=True)
                try:
                    compact_card = KyroContainer(accent_color=None)
                    compact_card.add_section(content=header_txt)
                    compact_card.add_separator(divider=True)
                    compact_card.add_text(meta_txt)
                    compact_card.add_separator(divider=True)
                    compact_card.add_text(f"**Executive Briefing:**\n{arrow} {smart_truncate(intel['summary'], 1800)}")
                    compact_card.add_separator(divider=True)
                    compact_card.add_text(footer_txt)
                    file_bytes.seek(0)
                    await send_container_response(
                        target_ch, compact_card, file=discord.File(fp=file_bytes, filename=filename)
                    )
                except Exception as inner_e:
                    logger.error(f"Failed fallback dispatch: {inner_e}")
                    try:
                        file_bytes.seek(0)
                        await target_ch.send(file=discord.File(fp=file_bytes, filename=filename))
                    except Exception as file_err:
                        logger.error(f"Failed transcript file fallback dispatch: {file_err}")

            # If command channel is different, leave a fleeting link notice
            if session.text_channel_id != target_ch.id:
                cmd_ch = guild.get_channel(session.text_channel_id)
                if isinstance(cmd_ch, discord.TextChannel):
                    try:
                        await cmd_ch.send(
                            f"-# {dot} 📝 Meeting summary and transcript file have been posted to {target_ch.mention}.",
                            delete_after=10.0,
                        )
                    except (discord.Forbidden, discord.HTTPException) as send_err:
                        logger.debug(f"Fleeting notice send notice: {send_err}")
        try:
            sink.destroy()
        except Exception as dest_err:
            logger.debug(f"Sink destroy cleanup notice: {dest_err}")

    # ------------------ COMMAND INTERFACE ------------------

    def _build_usage_card(self, ctx: CustomContext) -> KyroContainer:
        """Construct the Components V2 usage guide for meeting commands."""
        prefix = self.bot.guild_mgr.get_prefix(ctx.guild.id)
        dot = self.bot.custom_emojis.get("heart_dot", "•")

        container = KyroContainer(accent_color=None)
        container.add_section(
            content="**Meeting Commands**\n> *Autonomous voice meeting intelligence, diarization & summaries.*"
        )
        container.add_separator(divider=True)
        container.add_text(
            f"> {dot} `{prefix}meeting start`\n"
            f"> {dot} `{prefix}meeting stop`\n"
            f"> {dot} `{prefix}meeting show`\n"
            f"> {dot} `{prefix}meeting schedule`\n"
            f"> {dot} `{prefix}meeting setup`\n"
            f"> {dot} `{prefix}meeting channel <#channel|reset>`\n"
            f"> {dot} `{prefix}meeting enable`\n"
            f"> {dot} `{prefix}meeting disable`"
        )
        container.add_separator(divider=True)
        container.add_text(f"-# Requested by {ctx.author.display_name}")
        return container

    @commands.group(
        name="meeting",
        aliases=["meetings", "meet"],
        description="Autonomous VC Meeting Recording & Intelligence Summarization.",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def meeting_group(self, ctx: CustomContext) -> None:
        """Display Meeting usage guide when invoked without subcommands."""
        if ctx.invoked_subcommand is not None:
            return
        container = self._build_usage_card(ctx)
        await send_container_response(ctx, container)

    # ------------------ SCHEDULE COMMANDS ------------------

    @meeting_group.group(
        name="schedule",
        aliases=["schedules", "sched"],
        description="Configure automated recurring voice meeting schedules.",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def meeting_schedule_group(self, ctx: CustomContext) -> None:
        """Launch the 2-step interactive slider wizard to schedule automated meetings."""
        if ctx.invoked_subcommand is not None:
            return
        if not (ctx.author.guild_permissions.administrator or ctx.author.id == ctx.guild.owner_id):
            await ctx.send_warning("Only administrators can configure meeting schedules.")
            return

        wizard = MeetingScheduleWizard(self.bot, ctx.guild, ctx.author, self.repo)
        container = wizard.get_container()
        await send_container_response(ctx, container, view=wizard)

    @meeting_schedule_group.command(
        name="add",
        aliases=["create", "new"],
        description="Launch the 2-step slider wizard to schedule automated meetings.",
    )
    @commands.guild_only()
    async def meeting_schedule_add(self, ctx: CustomContext) -> None:
        """Launch the 2-step interactive slider wizard to schedule automated meetings."""
        if not (ctx.author.guild_permissions.administrator or ctx.author.id == ctx.guild.owner_id):
            await ctx.send_warning("Only administrators can configure meeting schedules.")
            return

        wizard = MeetingScheduleWizard(self.bot, ctx.guild, ctx.author, self.repo)
        container = wizard.get_container()
        await send_container_response(ctx, container, view=wizard)

    @meeting_schedule_group.command(
        name="list",
        aliases=["show"],
        description="List all automated meeting schedules for this server.",
    )
    @commands.guild_only()
    async def meeting_schedule_list(self, ctx: CustomContext) -> None:
        """Display all configured meeting schedules."""
        schedules = await self.repo.get_all_schedules(ctx.guild.id)
        if not schedules:
            c = KyroContainer(accent_color=None)
            c.add_text("## Meeting Schedules")
            c.add_separator(divider=True)
            c.add_text("> No automated meeting schedules configured.\n> Use `?meeting schedule` to configure one.")
            await send_container_response(ctx, c)
            return

        c = KyroContainer(accent_color=None)
        c.add_text("## Meeting Schedules")
        c.add_separator(divider=True)
        body = []
        for s in schedules:
            status = "Active" if s.get("enabled", True) else "Disabled"
            body.append(
                f"> • **ID `#{s['id']}`:** <#{s['voice_channel_id']}> | `{s['start_time']} – {s['end_time']}` (IST) | `{status}`"
            )
        c.add_section(content="\n".join(body))
        c.add_separator(divider=True)
        c.add_text(f"-# Use `{ctx.clean_prefix}meeting schedule delete <id>` to remove a schedule.")
        await send_container_response(ctx, c)

    @meeting_schedule_group.command(
        name="delete",
        aliases=["remove", "del"],
        description="Delete a configured meeting schedule by ID.",
    )
    @commands.guild_only()
    async def meeting_schedule_delete(self, ctx: CustomContext, schedule_id: int) -> None:
        """Remove a meeting schedule."""
        if not (ctx.author.guild_permissions.administrator or ctx.author.id == ctx.guild.owner_id):
            await ctx.send_warning("Only administrators can delete meeting schedules.")
            return

        await self.repo.delete_schedule(schedule_id, ctx.guild.id)
        c = KyroContainer(accent_color=None)
        c.add_text("## Meeting Schedule Deleted")
        c.add_separator(divider=True)
        c.add_text(f"> Schedule `#{schedule_id}` has been successfully removed.")
        await send_container_response(ctx, c)

    @meeting_group.command(name="setup", description="Launch the step-by-step Meeting Intelligence setup wizard.")
    async def meeting_setup(self, ctx: CustomContext) -> None:
        """Launch the Meeting Intelligence interactive setup wizard."""
        if not (ctx.author.guild_permissions.administrator or ctx.author.id == ctx.guild.owner_id):
            await ctx.send_warning("Only administrators can configure Meeting Intelligence.")
            return

        wizard = MeetingSetupWizard(self.bot, ctx.guild, ctx.author)
        container = wizard.get_dashboard_container()
        await send_container_response(ctx, container, view=wizard)

    @meeting_group.command(name="enable", description="Enable Meeting Intelligence on this server.")
    async def meeting_enable(self, ctx: CustomContext) -> None:
        """Turn on meeting recording and summary generation."""
        if not (ctx.author.guild_permissions.administrator or ctx.author.id == ctx.guild.owner_id):
            await ctx.send_warning("Only administrators can enable Meeting Intelligence.")
            return

        await self.repo.set_enabled(ctx.guild.id, True)

        dot = self.bot.custom_emojis.get("heart_dot", "•")
        sw_on = self.bot.custom_emojis.get("icon_switch_on", "[ON]")

        container = KyroContainer(accent_color=None)
        container.add_section(
            content="**Kyro Meeting Intelligence**\n> Meeting recording and intelligence are now enabled on this server."
        )
        container.add_separator(divider=True)
        container.add_text(
            f"> {dot} **Status:** {sw_on} `Enabled`\n"
            f"> {dot} **Quick Start:** Connect to any voice channel and run `{ctx.clean_prefix}meeting start`."
        )
        container.add_separator(divider=True)
        container.add_text(f"-# Enabled by {ctx.author.display_name} • <t:{int(time.time())}:f>")
        await send_container_response(ctx, container)

    @meeting_group.command(name="disable", description="Disable Meeting Intelligence on this server.")
    async def meeting_disable(self, ctx: CustomContext) -> None:
        """Turn off meeting recording and summary generation."""
        if not (ctx.author.guild_permissions.administrator or ctx.author.id == ctx.guild.owner_id):
            await ctx.send_warning("Only administrators can disable Meeting Intelligence.")
            return

        session = self._sessions.pop(ctx.guild.id, None)
        if session:
            try:
                session.voice_client.stop_listening()
                await session.voice_client.disconnect(force=True)
                session.voice_client.cleanup()
                session.sink.destroy()
            except Exception as vc_err:
                logger.debug(f"Disable meeting cleanup notice: {vc_err}")
            try:
                self.bot._connection._remove_voice_client(ctx.guild.id)
            except Exception as rvc_err:
                logger.debug(f"Disable remove voice client notice: {rvc_err}")

        await self.repo.set_enabled(ctx.guild.id, False)

        dot = self.bot.custom_emojis.get("heart_dot", "•")
        sw_off = self.bot.custom_emojis.get("icon_switch_off", "[OFF]")

        container = KyroContainer(accent_color=None)
        container.add_section(content="**Kyro Meeting Intelligence**\n> Meeting recording is now disabled on this server.")
        container.add_separator(divider=True)
        container.add_text(
            f"> {dot} **Status:** {sw_off} `Disabled`\n"
            f"> {dot} **Notice:** Use `{ctx.clean_prefix}meeting enable` or `{ctx.clean_prefix}meeting setup` to re-enable."
        )
        container.add_separator(divider=True)
        container.add_text(f"-# Disabled by {ctx.author.display_name} • <t:{int(time.time())}:f>")
        await send_container_response(ctx, container)

    @meeting_group.command(
        name="channel",
        aliases=["setchannel", "feed"],
        description="Set or reset the meeting reports channel.",
    )
    async def meeting_channel(
        self, ctx: CustomContext, channel: Optional[discord.TextChannel] = None
    ) -> None:
        """Set designated meeting feed channel, or reset to auto-create."""
        if not (ctx.author.guild_permissions.administrator or ctx.author.id == ctx.guild.owner_id):
            await ctx.send_warning("Only administrators can configure the meeting channel.")
            return

        dot = self.bot.custom_emojis.get("heart_dot", "•")

        if channel is None:
            await self.repo.set_channel(ctx.guild.id, None)
            container = KyroContainer(accent_color=None)
            container.add_section(
                content="**Meeting Feed Channel Reset**\n> Summary destination has been reset to auto-create `#kyro-meetings`."
            )
            container.add_separator(divider=True)
            container.add_text(
                f"> {dot} **Destination:** `Auto-create (#kyro-meetings)`\n"
                f"> {dot} **Tip:** Specify a channel with `{ctx.clean_prefix}meeting channel #channel` to customize."
            )
            container.add_separator(divider=True)
            container.add_text(f"-# Configured by {ctx.author.display_name} • <t:{int(time.time())}:f>")
            await send_container_response(ctx, container)
            return

        perms = channel.permissions_for(ctx.guild.me)
        if not (perms.view_channel and perms.send_messages and perms.embed_links):
            await ctx.send_warning(
                f"Kyro lacks permissions (`View Channel`, `Send Messages`, `Embed Links`) in {channel.mention}."
            )
            return

        await self.repo.set_channel(ctx.guild.id, channel.id)

        container = KyroContainer(accent_color=None)
        container.add_section(
            content=f"**Meeting Feed Channel Configured**\n> Meeting executive reports will now be delivered to {channel.mention}."
        )
        container.add_separator(divider=True)
        container.add_text(
            f"> {dot} **Feed Channel:** {channel.mention}\n"
            f"> {dot} **Channel ID:** `{channel.id}`\n"
            f"> {dot} **How to reset:** Use `{ctx.clean_prefix}meeting channel` without arguments."
        )
        container.add_separator(divider=True)
        container.add_text(f"-# Configured by {ctx.author.display_name} • <t:{int(time.time())}:f>")
        await send_container_response(ctx, container)

    @meeting_group.command(name="show", aliases=["status", "info", "config"], description="Show Meeting status, feed channel, and metrics.")
    async def meeting_show(self, ctx: CustomContext) -> None:
        """Display live meeting configuration and active session status."""
        await self._show_meeting_status(ctx)

    async def _show_meeting_status(self, ctx: CustomContext) -> None:
        """Helper to build and send the comprehensive Meeting Status card."""
        guild = ctx.guild
        settings = await self._get_meeting_settings(guild.id)
        is_enabled = settings.get("enabled", True)
        ch_id = settings.get("channel_id")
        privacy_mode = settings.get("privacy_mode", "locked")
        enabled_modules = settings.get("modules", set())

        dot = self.bot.custom_emojis.get("heart_dot", "•")
        sw_on = self.bot.custom_emojis.get("icon_switch_on", "[ON]")
        sw_off = self.bot.custom_emojis.get("icon_switch_off", "[OFF]")
        status_sw = sw_on if is_enabled else sw_off

        # Channel display
        if ch_id:
            ch_obj = guild.get_channel(ch_id)
            ch_disp = ch_obj.mention if ch_obj else f"`#deleted-channel` (ID: `{ch_id}`)"
        else:
            ch_disp = "`Auto-create (#kyro-meetings)`"

        privacy_names = {
            "locked": "Locked (Read-Only)",
            "hidden": "Hidden (Private)",
            "public": "Normal (Public)",
        }
        priv_disp = f"`{privacy_names.get(privacy_mode, 'Locked')}`"

        total_mods = 5
        sel_count = len(enabled_modules)
        mod_disp = (
            f"`All Modules Active ({total_mods}/{total_mods})`"
            if sel_count >= total_mods
            else f"`{sel_count}/{total_mods} Modules Active`"
        )

        # Total meetings logged count
        try:
            total_sessions = await self.repo.get_total_sessions_count(guild.id)
        except Exception:
            total_sessions = 0

        # Active session state
        active_session = self._sessions.get(guild.id)
        if active_session:
            elapsed = int(time.time() - active_session.start_time)
            vc = guild.get_channel(active_session.voice_channel_id)
            vc_name = vc.name if vc else "Voice"
            session_line = f"`Recording in {vc_name} ({elapsed // 60}m {elapsed % 60}s)`"
        elif guild.id in self._connecting_guilds:
            session_line = "`Connecting to Voice Channel...`"
        else:
            session_line = "`Standby (No Active Meeting)`"

        container = KyroContainer(accent_color=None)
        container.add_section(
            content=(
                "**Kyro Meeting Intelligence**\n"
                "> *AI-powered voice meeting recording, transcription, and executive reports.*"
            )
        )
        container.add_separator(divider=True)
        container.add_text(
            f"> {dot} **Status:** {status_sw}\n"
            f"> {dot} **Intelligence Modules:** {mod_disp}\n"
            f"> {dot} **Summary Channel:** {ch_disp}\n"
            f"> {dot} **Channel Access:** {priv_disp}\n"
            f"> {dot} **Active Session:** {session_line}\n"
            f"> {dot} **Total Meetings Logged:** `{total_sessions}`"
        )
        container.add_separator(divider=True)
        container.add_text(
            f"> **Quick Start:** Connect to any VC and type `{ctx.clean_prefix}meeting start`.\n"
            f"> **Reconfigure:** Use `{ctx.clean_prefix}meeting setup` or `{ctx.clean_prefix}meeting channel`."
        )
        container.add_separator(divider=True)
        container.add_text(f"-# Kyro Voice Intelligence • <t:{int(time.time())}:f>")
        await send_container_response(ctx, container)

    @meeting_group.command(name="start", description="Start an autonomous meeting recording session in your VC.")
    async def meeting_start(self, ctx: CustomContext) -> None:
        """Connect to author's voice channel and initiate recording sink."""
        guild = ctx.guild
        author = ctx.author

        # Check if meeting intelligence is enabled
        settings = await self._get_meeting_settings(guild.id)
        if not settings.get("enabled", True):
            await ctx.send_warning(
                f"Meeting Intelligence is currently **disabled** on this server. Use `{ctx.clean_prefix}meeting enable` or `{ctx.clean_prefix}meeting setup` to enable."
            )
            return

        # Check voice state
        if not isinstance(author, discord.Member) or not author.voice or not author.voice.channel:
            await ctx.send_warning("You must be connected to a **Voice Channel** to start a meeting.")
            return

        vc = author.voice.channel

        # Pre-flight voice channel permissions and capacity checks
        me = guild.me
        perms = vc.permissions_for(me)
        if not perms.connect:
            await ctx.send_warning(f"Kyro lacks **Connect** permission to join {vc.mention}.")
            return
        if vc.user_limit and vc.user_limit > 0:
            if len(vc.members) >= vc.user_limit and not perms.move_members:
                await ctx.send_warning(f"Voice channel {vc.mention} is full (`{len(vc.members)}/{vc.user_limit}`).")
                return

        # Check if meeting already active
        if guild.id in self._sessions:
            active_s = self._sessions[guild.id]
            is_active = False
            if active_s and active_s.voice_client:
                is_active = getattr(active_s.voice_client, "is_connected", lambda: False)()
            if not is_active:
                logger.info(f"Guild {guild.id}: Stale meeting session detected without live voice client. Auto-recovering...")
                self._sessions.pop(guild.id, None)
            else:
                curr_vc = guild.get_channel(active_s.voice_channel_id)
                vc_str = curr_vc.mention if curr_vc else "another voice channel"
                await ctx.send_warning(f"A meeting is already active in {vc_str}. Use `,meeting stop` first.")
                return

        # Concurrency safety: check if Lavalink music is actively playing or queued
        try:
            music_cog = self.bot.get_cog("Music")
            if music_cog and hasattr(music_cog, "controller"):
                m_player = music_cog.controller.get_player(guild.id)
                if m_player and (m_player.is_playing or len(m_player.queue) > 0):
                    await ctx.send_warning(
                        "Music playback or queue is currently active in this server. Please stop music before starting a meeting session."
                    )
                    return
        except Exception as mc_err:
            logger.debug(f"Pre-meeting music cog check notice: {mc_err}")

        if guild.id in self._connecting_guilds:
            await ctx.send_warning("A voice connection attempt is already in progress for this server. Please wait a moment.")
            return

        self._connecting_guilds.add(guild.id)
        try:
            # Cleanly disconnect any idle, stale, or existing voice connection before attaching VoiceRecvClient
            had_previous_voice = bool(guild.voice_client or (guild.me.voice and guild.me.voice.channel))
            if had_previous_voice:
                try:
                    music_cog = self.bot.get_cog("Music")
                    if music_cog and hasattr(music_cog, "controller"):
                        m_player = music_cog.controller.get_player(guild.id)
                        if m_player:
                            m_player.cancel_empty_vc_timer(auto_resume=False)
                            m_player.voice_client = None
                except Exception as m_clean_err:
                    logger.debug(f"Pre-meeting music cleanup notice: {m_clean_err}")

                existing_vc = guild.voice_client
                if existing_vc:
                    try:
                        if hasattr(existing_vc, "stop_listening"):
                            existing_vc.stop_listening()
                    except Exception as sl_err:
                        logger.debug(f"Stop listening notice: {sl_err}")
                    try:
                        await asyncio.wait_for(existing_vc.disconnect(force=True), timeout=3.0)
                    except Exception as disc_err:
                        logger.debug(f"Disconnect notice: {disc_err}")
                    try:
                        existing_vc.cleanup()
                    except Exception as cl_err:
                        logger.debug(f"VC cleanup notice: {cl_err}")
                try:
                    self.bot._connection._remove_voice_client(guild.id)
                except Exception as rvc_err:
                    logger.debug(f"Remove voice client notice: {rvc_err}")
                await asyncio.sleep(0.5)

            # Auto-ensure meeting channel if not yet created
            settings = await self._get_meeting_settings(guild.id)
            if not settings.get("channel_id"):
                target_ch, _ = await ensure_meeting_channel(
                    self.bot, guild, author, privacy_mode=settings.get("privacy_mode", "locked")
                )
                if target_ch:
                    await self.repo.set_channel(
                        guild.id,
                        target_ch.id,
                        privacy_mode=settings.get("privacy_mode", "locked"),
                    )

            # Check voice receiver module availability
            if not VOICE_RECV_AVAILABLE or voice_recv is None:
                await ctx.send_warning(
                    "Voice receiver module (`discord-ext-voice-recv`) is not active in this bot environment.\n"
                    "Please run `pip install discord-ext-voice-recv` on the server."
                )
                return

            # Connect with VoiceRecvClient (automated retry & reconnect=True for Discord 4006 session recovery)
            voice_client: Optional[voice_recv.VoiceRecvClient] = None
            last_conn_err: Optional[Exception] = None

            for attempt in range(3):
                try:
                    if hasattr(self.bot._connection, "_voice_clients"):
                        self.bot._connection._remove_voice_client(guild.id)

                    voice_client = await vc.connect(
                        cls=voice_recv.VoiceRecvClient, timeout=20.0, reconnect=True, self_deaf=False, self_mute=False
                    )
                    if voice_client and voice_client.is_connected():
                        break
                except Exception as e:
                    last_conn_err = e
                    logger.warning(f"Guild {guild.id}: VoiceRecvClient connect attempt {attempt + 1} notice: {e}")
                    try:
                        if guild.voice_client:
                            await asyncio.wait_for(guild.voice_client.disconnect(force=True), timeout=3.0)
                    except Exception as disc_err:
                        logger.debug(f"Connect retry disconnect notice: {disc_err}")
                    try:
                        self.bot._connection._remove_voice_client(guild.id)
                    except Exception as rvc_err:
                        logger.debug(f"Connect retry remove client notice: {rvc_err}")
                    await asyncio.sleep(1.0 + attempt * 0.5)

            if not voice_client or not voice_client.is_connected():
                logger.error(f"Failed to connect to VC for meeting in guild {guild.id}: {last_conn_err}", exc_info=True)
                await ctx.send_error(f"Could not connect to voice channel: `{last_conn_err}`", ephemeral=False)
                return

            # Wait up to 5s for initial voice gateway secret_key (XSalsa20/ChaCha20 transport encryption)
            for _ in range(50):
                if voice_client.is_connected() and getattr(voice_client, "secret_key", None):
                    break
                await asyncio.sleep(0.1)

            if not (voice_client.is_connected() and getattr(voice_client, "secret_key", None)):
                try:
                    await voice_client.disconnect(force=True)
                except Exception as disc_err:
                    logger.debug(f"Secret key timeout disconnect notice: {disc_err}")
                await ctx.send_error("Could not complete Discord voice encryption handshake. Please try again.", ephemeral=False)
                return

            # Proactively ensure DAVE session is initialized and MLS Key Package is transmitted if DAVE is active
            conn = getattr(voice_client, "_connection", None)
            for _ in range(25):  # Wait up to 2.5s for DAVE protocol / session initialization
                dave_ver = getattr(conn, "dave_protocol_version", 0) if conn else 0
                dave = getattr(conn, "dave_session", None) if conn else None
                if conn and dave_ver > 0 and dave is None:
                    try:
                        await conn.reinit_dave_session()
                        logger.info(f"Initialized DAVE v{dave_ver} session and transmitted MLS Key Package.")
                        break
                    except Exception as e:
                        logger.warning(f"Notice during DAVE init: {e}")
                if dave is not None:
                    break
                await asyncio.sleep(0.1)

            sink = MeetingAudioSink(noise_gate=0)
            sink._voice_client = voice_client
            if conn:
                conn._kyro_sink = sink
            try:
                voice_client.listen(sink)
            except Exception as e:
                logger.error(f"Failed to attach sink in guild {guild.id}: {e}", exc_info=True)
                try:
                    await voice_client.disconnect(force=True)
                except Exception as disc_err:
                    logger.debug(f"Sink attach fail disconnect notice: {disc_err}")
                await ctx.send_error(f"Failed to initiate voice receive pipeline: `{e}`", ephemeral=False)
                return

            # Force-resume discord.py SocketReader to guarantee UDP packet loop is unblocked
            try:
                sock_reader = getattr(voice_client._connection, "_socket_reader", None)
                if sock_reader:
                    # SocketReader.resume() takes no arguments — our monkey-patch in the
                    # imports section already cleared _idle_paused and set _running on register().
                    # Calling resume() here ensures it stays unblocked if it ever re-paused.
                    sock_reader.resume()
                    logger.info(f"Unblocked and force-resumed SocketReader (running={sock_reader._running.is_set()})")
            except Exception as _sr_err:
                logger.warning(f"Failed to force-resume SocketReader: {_sr_err}")

            # Prime Discord Voice SFU and punch UDP firewall hole to start receiving participant audio
            try:
                if hasattr(voice_client, "ws") and voice_client.ws:
                    await voice_client.ws.speak(discord.gateway.SpeakingState.voice)
                    for _ in range(5):
                        voice_client.send_audio_packet(b"\xf8\xff\xfe", encode=False)
                        await asyncio.sleep(0.02)
                    await voice_client.ws.speak(discord.gateway.SpeakingState.none)
            except Exception as e:
                logger.debug(f"Notice priming voice gateway speaking state: {e}")

            new_session = MeetingSession(
                guild_id=guild.id,
                voice_channel_id=vc.id,
                text_channel_id=ctx.channel.id,
                host_id=author.id,
                start_time=time.time(),
                voice_client=voice_client,
                sink=sink,
            )
            new_session.monitor_task = asyncio.create_task(self._live_session_monitor(new_session))
            self._sessions[guild.id] = new_session

            dot = self.bot.custom_emojis.get("heart_dot", "•")
            sw_on = self.bot.custom_emojis.get("icon_switch_on", "[ON]")

            # Fetch destination channel mention
            settings = await self._get_meeting_settings(guild.id)
            ch_id = settings.get("channel_id")
            dest_str = f"<#{ch_id}>" if ch_id else ctx.channel.mention

            container = KyroContainer(accent_color=None)
            container.add_section(
                content=f"**Kyro Meeting Started**\n> *Connected to **{vc.name}**. Voice intelligence is active.*"
            )
            container.add_separator(divider=True)
            container.add_text(
                f"> {dot} **Room:** {vc.mention}\n"
                f"> {dot} **Recording Status:** {sw_on} `Listening & Diarizing`\n"
                f"> {dot} **Summary Destination:** {dest_str}\n"
                f"> {dot} **How to finish:** Use `,meeting stop` when your meeting concludes."
            )
            container.add_separator(divider=True)
            container.add_text(
                f"-# Started by {author.display_name} • <t:{int(time.time())}:f>\n"
                f"-# Privacy Notice: Audio in this channel is recorded and processed by AI solely for generating meeting minutes and action items."
            )
            await send_container_response(ctx, container)
        finally:
            self._connecting_guilds.discard(guild.id)

    @meeting_group.command(name="stop", aliases=["end"], description="Stop the meeting and generate summary.")
    async def meeting_stop(self, ctx: CustomContext) -> None:
        """Stop voice listening, disconnect VC, and generate executive summary."""
        guild = ctx.guild
        session = self._sessions.get(guild.id)

        if not session:
            await ctx.send_warning("There is no active meeting session in this server.")
            return

        # Restrict stop command to host, administrators, or current VC participants
        is_host = ctx.author.id == session.host_id
        is_admin = (
            ctx.author.guild_permissions.administrator
            or ctx.author.guild_permissions.manage_guild
            or ctx.author.id == guild.owner_id
        )
        in_vc = (
            isinstance(ctx.author, discord.Member)
            and ctx.author.voice
            and ctx.author.voice.channel
            and ctx.author.voice.channel.id == session.voice_channel_id
        )
        if not (is_host or is_admin or in_vc):
            await ctx.send_warning(
                "Only the meeting host, an administrator, or members in the meeting VC can stop this session."
            )
            return

        self._sessions.pop(guild.id, None)

        # Disconnect gracefully
        try:
            session.voice_client.stop_listening()
            await asyncio.wait_for(session.voice_client.disconnect(force=True), timeout=2.0)
            session.voice_client.cleanup()
        except Exception as e:
            logger.debug(f"Notice during meeting disconnect: {e}")
        try:
            self.bot._connection._remove_voice_client(guild.id)
        except Exception as rvc_err:
            logger.debug(f"Disconnect remove voice client notice: {rvc_err}")
        try:
            await guild.change_voice_state(channel=None)
        except Exception as cvs_err:
            logger.debug(f"Disconnect change voice state notice: {cvs_err}")

        duration = int(time.time() - session.start_time)
        if duration < 10:
            if session.monitor_task and not session.monitor_task.done():
                session.monitor_task.cancel()
            for t in list(session.pending_tasks):
                if not t.done():
                    t.cancel()
            session.sink.destroy()
            container = KyroContainer(accent_color=None)
            container.add_section(
                content="**Meeting Concluded**\n> The meeting was stopped after less than 10 seconds. Session discarded without generating a summary."
            )
            container.add_separator(divider=True)
            container.add_text(f"-# Stopped by {ctx.author.display_name} • Duration: `{duration}s`")
            await send_container_response(ctx, container)
            return

        dot = self.bot.custom_emojis.get("heart_dot", "•")

        # Inform channel that AI processing is underway
        toast = await ctx.send(f"-# {dot} Finalizing meeting audio and synthesizing executive report...")

        # Process in background task
        async def _run_process() -> None:
            try:
                await self._process_meeting_completion(session)
            finally:
                try:
                    await toast.delete()
                except (discord.NotFound, discord.Forbidden):
                    # Toast message already gone or missing permission
                    pass
                except Exception as toast_del_err:
                    logger.debug(f"Toast delete notice: {toast_del_err}")

        create_tracked_task(_run_process(), name="meeting_run_process")

    @commands.Cog.listener("on_voice_state_update")
    async def on_voice_state_update_handler(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        """Auto-finish meeting if all members leave the meeting VC."""
        # Ignore voice state updates where channel did not change (mute/unmute/deafen/stream)
        if before.channel == after.channel:
            return

        guild = member.guild
        session = self._sessions.get(guild.id)
        if not session:
            if not member.bot and after.channel and after.channel != before.channel:
                if guild.id not in self._connecting_guilds:
                    create_tracked_task(
                        self._check_schedule_auto_join(guild, member, after.channel),
                        name="meeting_auto_join_check",
                    )
            return

        # Check if the bot itself was disconnected from voice
        if self.bot.user and member.id == self.bot.user.id:
            if after.channel is None:
                # Guard against spurious / delayed gateway disconnect events when client is still alive
                if session.voice_client and session.voice_client.is_connected():
                    logger.debug(f"Guild {guild.id}: Received null voice state but VoiceRecvClient is still connected. Ignoring.")
                    return

                logger.info(f"Bot was disconnected from meeting VC in guild {guild.id}. Finalizing session...")
                active_s = self._sessions.pop(guild.id, None)
                if active_s:
                    try:
                        active_s.voice_client.stop_listening()
                        active_s.voice_client.cleanup()
                    except Exception as disc_cleanup_err:
                        logger.debug(f"Disconnect cleanup notice: {disc_cleanup_err}")
                    # Only synthesize AI completion if meeting ran for at least 10 seconds
                    if time.time() - active_s.start_time >= 10.0:
                        create_tracked_task(
                            self._process_meeting_completion(active_s),
                            name="meeting_dc_completion",
                        )
                    else:
                        if active_s.monitor_task and not active_s.monitor_task.done():
                            active_s.monitor_task.cancel()
                        for t in list(active_s.pending_tasks):
                            if not t.done():
                                t.cancel()
                        active_s.sink.destroy()
                        logger.info(f"Guild {guild.id}: Meeting disconnected <10s after start ({time.time() - active_s.start_time:.1f}s); cleanly discarded.")
            return

        if member.bot:
            return

        # Check if auto_leave is enabled in guild settings
        settings = await self._get_meeting_settings(guild.id)
        if "auto_leave" not in settings.get("modules", set()):
            return

        # Check if change affected our meeting VC
        if before.channel and before.channel.id == session.voice_channel_id:
            non_bots = [m for m in before.channel.members if not m.bot]
            if len(non_bots) == 0:
                logger.info(f"Auto-stopping meeting in guild {guild.id} because VC is now empty.")
                active_s = self._sessions.pop(guild.id, None)
                if active_s:
                    try:
                        active_s.voice_client.stop_listening()
                        await asyncio.wait_for(active_s.voice_client.disconnect(force=True), timeout=2.0)
                        active_s.voice_client.cleanup()
                    except Exception as sl_err:
                        logger.debug(f"Stop listening/cleanup notice: {sl_err}")
                    try:
                        self.bot._connection._remove_voice_client(guild.id)
                    except Exception as rvc_err:
                        logger.debug(f"Remove client notice: {rvc_err}")
                    try:
                        await guild.change_voice_state(channel=None)
                    except Exception as cvs_err:
                        logger.debug(f"Change voice state notice: {cvs_err}")
                    if time.time() - active_s.start_time >= 10.0:
                        create_tracked_task(
                            self._process_meeting_completion(active_s),
                            name="meeting_empty_completion",
                        )
                    else:
                        if active_s.monitor_task and not active_s.monitor_task.done():
                            active_s.monitor_task.cancel()
                        for t in list(active_s.pending_tasks):
                            if not t.done():
                                t.cancel()
                        active_s.sink.destroy()
                        logger.info(f"Guild {guild.id}: Meeting ended due to empty VC in <10s; cleanly discarded.")


async def setup(bot: KyroBot) -> None:
    """Register MeetingCog."""
    await bot.add_cog(MeetingCog(bot))

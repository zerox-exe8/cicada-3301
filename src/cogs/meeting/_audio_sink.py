"""
Kyro Discord Bot - Meeting Audio Sink and DAVE Voice Patches
Isolated voice_recv patches, Whisper availability detection, and MeetingAudioSink / MeetingSession.
"""

from __future__ import annotations

import array
import asyncio
import io
import logging
import struct
import threading
import time
import wave
from dataclasses import dataclass, field
from typing import Any, Optional

import discord

logger = logging.getLogger("Kyro.Meeting")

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



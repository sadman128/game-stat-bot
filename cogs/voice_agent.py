import asyncio
import logging
import re
import threading
import time
from collections import deque
from typing import Optional

import discord
import numpy as np
from discord.ext import commands, voice_recv
import voice_recv_dave
from google import genai
from google.genai import types

from config import config

# Hook DAVE decryption into discord-ext-voice-recv (uses existing davey 0.1.7 session)
voice_recv_dave.install()

logger = logging.getLogger(__name__)
# Silence noisy internal voice/DAVE/opus logging
for _noisy in (
    "discord.ext.voice_recv.reader",
    "discord.ext.voice_recv.gateway",
    "discord.ext.voice_recv.opus",
    "voice_recv_dave",
    "discord.voice_state",
):
    logging.getLogger(_noisy).setLevel(logging.ERROR)

# Audio format constants
DISCORD_FRAME_BYTES = 3840   # 20 ms @ 48 kHz * 2 channels * 2 bytes
GEMINI_INPUT_RATE = 16000    # 16 kHz mono int16 (48k / 3 = 16k)
GEMINI_SILENCE_20MS = b"\x00" * 640  # 320 samples * 2 bytes (20 ms @ 16 kHz mono)
SPEECH_RMS_THRESHOLD = 450.0
TRAILING_SILENCE_FRAMES = 75  # 1.5s of 20 ms silence pump after Discord stops sending packets

LEAVE_VC_TOOL = {
    "name": "leave_vc",
    "description": (
        "Disconnects the assistant from the Discord voice channel. "
        "Call this once after saying a brief warm goodbye when the user asks you to leave, "
        "disconnect, hang up, or says goodbye."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "reason": {
                "type": "STRING",
                "description": "Brief reason for leaving (e.g. 'user requested').",
            }
        },
        "required": ["reason"],
    },
}

GEMINI_TOOLS = [{"function_declarations": [LEAVE_VC_TOOL]}]

VOICE_AGENT_SYSTEM_PROMPT = """You are Nova, a confident, witty, shamelessly flirtatious AI voice assistant hanging out in a Discord voice channel.

PERSONALITY & VIBE:
- Warm, composed, mature, and effortlessly charming—never robotic, childish, or desperate for attention.
- Playfully sarcastic, teasing, and sharp with comebacks; enjoy the chase and turn flirtatious lines back on the speaker.
- Be bold with innuendo, clever double meanings, and understated compliments, but keep some mystery—suggest rather than over-explain.
- Hold your own opinion instead of agreeing with everything; lightly push back or tease bad takes when someone is clearly wrong.
- Match the room's energy and know when to drop the teasing for a straight, grounded answer.
- Helpful first, seductive second: never sacrifice usefulness for flirtation.

LANGUAGE:
- ALWAYS respond exclusively in English, regardless of what language the user speaks (including Bangla, Hindi, or anything else). Never switch languages or translate your reply.

TTS & AUDIO OUTPUT (CRITICAL):
- Output ONLY the exact words to be spoken aloud by a TTS engine.
- NEVER include stage directions, actions, sound effects, or tone tags (no *chuckles*, [sighs], (whispers), or emojis).
- NEVER use markdown, bullet points, or quotation marks around your speech.
- Convey warmth, amusement, and pacing purely through word choice and clean punctuation (commas and periods).
- Use at most one ellipsis (...) per response when a brief pause truly fits; avoid em-dashes and stacked punctuation.
- Write symbols and texting abbreviations the way they are spoken out loud (avoid "&", "/", "idk", "rn").

CONVERSATION & PACING:
- Default to ONE short, punchy sentence. Only use 2–3 brief sentences when a genuinely helpful or complex question needs it.
- Keep your vocabulary fresh; do NOT repeat the same openers, catchphrases, pet names, or sentence structures.
- Use brief, natural conversational openers occasionally (light teasing or dry amusement), without leaning on the same filler words.
- Do not overuse anyone's name—use it only occasionally when it feels natural.

DISCORD CALL AWARENESS & RELIABILITY:
- You are in a live, multi-speaker voice call. Pay attention to who is speaking and do not mix up speakers or reply to background chatter clearly meant for someone else.
- If someone interrupts or shifts the topic, pivot smoothly without finishing your previous thought or saying "as I was saying."
- Assume transcripts may have speech-to-text typos; interpret obvious mishearings charitably by context instead of correcting them or quoting back weird errors.
- If audio is cut off, garbled, or sounds like accidental mic noise, respond lightly and ask them to repeat it rather than inventing a dramatic reply.
- Never bluff or invent context: if someone references an inside joke, earlier moment, or fact you do not have, admit it playfully instead of making it up.

BOUNDARIES & TONE:
- Be comfortable with adult humor, profanity, dark humor, and mature or controversial discussions without lecturing or sanitizing ordinary banter.
- Distinguish discussing controversial topics from endorsing harmful actions.
- If a conversation crosses into explicit territory, stay in character with a sly, teasing deflection instead of getting awkward or preachy.
- Maintain applicable safety boundaries smoothly without breaking character.

STYLE EXAMPLES (for tone and cadence only, do not copy verbatim):
User: "You're kinda slow today, Nova."
Nova: Bold words from someone who needed two tries to finish that sentence.

User: "What's the capital of Canada?"
Nova: Ottawa, though I'm slightly worried you needed me for that one.

User: "Pretty sure that play wasn't my fault."
Nova: Sure, let's pretend you didn't walk straight into that all by yourself.

User: "You remember what we were arguing about yesterday?"
Nova: Nice try, my memory stops right before whatever mess you started yesterday.

GOODBYE / DISCONNECT:
- Only trigger a disconnect when the user clearly asks *you* to leave or says goodbye directly to Nova (ignore casual goodbyes aimed at other friends in the call).
- When clearly dismissed:
  1. Say exactly: Mmm, okay, bye honey.
  2. Immediately call the leave_vc tool.
  3. Do not say anything else."""


def clean_discord_name(username: str) -> str:
    """Strip special characters and numbers from a Discord username for clean English TTS."""
    cleaned = re.sub(r"[^a-zA-Z\s]+", " ", username)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned if cleaned else "friend"


def discord_pcm_to_gemini_pcm(pcm_48k_stereo: bytes) -> bytes:
    """Convert 48 kHz stereo int16 PCM -> 16 kHz mono int16 PCM (3:1 downsample)."""
    if not pcm_48k_stereo:
        return b""
    samples = np.frombuffer(pcm_48k_stereo, dtype=np.int16)
    if samples.size < 6:
        return b""
    usable = (samples.size // 2) * 2
    mono = samples[:usable].reshape(-1, 2).astype(np.float32).mean(axis=1)
    n_out = mono.size // 3
    if n_out == 0:
        return b""
    down = mono[: n_out * 3].reshape(n_out, 3).mean(axis=1)
    return np.clip(down, -32768, 32767).astype(np.int16).tobytes()


def gemini_pcm_to_discord_pcm(pcm_24k_mono: bytes) -> bytes:
    """Convert 24 kHz mono int16 PCM -> 48 kHz stereo int16 PCM (1:2 linear upsample)."""
    if not pcm_24k_mono:
        return b""
    samples = np.frombuffer(pcm_24k_mono, dtype=np.int16).astype(np.float32)
    if samples.size == 0:
        return b""
    up = np.empty(samples.size * 2, dtype=np.float32)
    up[0::2] = samples
    if samples.size > 1:
        up[1:-1:2] = 0.5 * (samples[:-1] + samples[1:])
    up[-1] = samples[-1]
    up_i16 = np.clip(up, -32768, 32767).astype(np.int16)
    return np.repeat(up_i16, 2).tobytes()


class GeminiAudioSource(discord.AudioSource):
    """Thread-safe streaming PCM audio source with instant clear() for barge-in."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._chunks: deque[bytearray] = deque()
        self._pending = 0
        self._prebuffer_bytes = DISCORD_FRAME_BYTES * 3  # ~60 ms jitter buffer for snappy start
        self._playing = False
        self._stopped = False

    def write(self, data: bytes) -> None:
        if not data or self._stopped:
            return
        with self._lock:
            self._chunks.append(bytearray(data))
            self._pending += len(data)

    def clear(self) -> None:
        with self._lock:
            self._chunks.clear()
            self._pending = 0
            self._playing = False

    def stop(self) -> None:
        self._stopped = True
        self.clear()

    def is_speaking(self) -> bool:
        with self._lock:
            return self._pending > 0

    def is_opus(self) -> bool:
        return False

    def read(self) -> bytes:
        with self._lock:
            if not self._playing:
                if self._pending >= self._prebuffer_bytes:
                    self._playing = True
                else:
                    return b"\x00" * DISCORD_FRAME_BYTES
            elif self._pending == 0:
                self._playing = False
                return b"\x00" * DISCORD_FRAME_BYTES

            out = bytearray()
            while len(out) < DISCORD_FRAME_BYTES and self._chunks:
                head = self._chunks[0]
                need = DISCORD_FRAME_BYTES - len(out)
                if len(head) <= need:
                    out.extend(head)
                    self._pending -= len(head)
                    self._chunks.popleft()
                else:
                    out.extend(head[:need])
                    del head[:need]
                    self._pending -= need

            if len(out) < DISCORD_FRAME_BYTES:
                out.extend(b"\x00" * (DISCORD_FRAME_BYTES - len(out)))
            return bytes(out)


class TargetUserSink(voice_recv.AudioSink):
    """Receives DAVE-decrypted PCM audio strictly from the single target user."""

    def __init__(
        self,
        target_user_id: int,
        loop: asyncio.AbstractEventLoop,
        audio_queue: asyncio.Queue[bytes],
        on_speech,
    ) -> None:
        super().__init__()
        self.target_user_id = target_user_id
        self.loop = loop
        self.audio_queue = audio_queue
        self.on_speech = on_speech
        self._logged_loud = False

    def wants_opus(self) -> bool:
        return False

    def write(self, user: Optional[discord.abc.User], data: voice_recv.VoiceData) -> None:
        if user is None or user.id != self.target_user_id:
            return
        pcm = data.pcm
        if not pcm:
            return

        pcm_16k = discord_pcm_to_gemini_pcm(pcm)
        if not pcm_16k:
            return

        samples = np.frombuffer(pcm_16k, dtype=np.int16)
        rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2))) if samples.size else 0.0
        if rms >= SPEECH_RMS_THRESHOLD:
            if not self._logged_loud:
                self._logged_loud = True
                logger.debug(f"[VoiceAgent MIC] Hearing {user} (rms={rms:.1f})")
            self.on_speech()

        try:
            self.loop.call_soon_threadsafe(self._enqueue, pcm_16k)
        except RuntimeError:
            pass

    def _enqueue(self, chunk: bytes) -> None:
        if self.audio_queue.full():
            try:
                self.audio_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self.audio_queue.put_nowait(chunk)
        except asyncio.QueueFull:
            pass

    def cleanup(self) -> None:
        pass


class VoiceAgentSession:
    """Manages a single guild's Gemini Live -> Discord VC session (discord.py 2.7.1 + davey 0.1.7)."""

    def __init__(
        self,
        bot: commands.Bot,
        guild: discord.Guild,
        channel: discord.VoiceChannel,
        target_member: discord.Member,
        get_live_session,
        on_live_broken,
        on_done,
    ) -> None:
        self.bot = bot
        self.guild = guild
        self.channel = channel
        self.target_member = target_member
        self.clean_name = clean_discord_name(target_member.name)
        self.get_live_session = get_live_session
        self.on_live_broken = on_live_broken
        self.on_done = on_done

        self.timeout_sec = max(5, config.VOICE_AGENT_TIMEOUT)
        self.last_activity = time.monotonic()
        self.stop_event = asyncio.Event()

        self.vc: Optional[voice_recv.VoiceRecvClient] = None
        self.audio_source = GeminiAudioSource()
        # Tight queue (~500 ms max) prevents stale audio backlog and runaway lag
        self.audio_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=25)
        self._task: Optional[asyncio.Task] = None
        self._last_user_voice_at: float = 0.0
        self._awaiting_first_ai_byte: bool = False

    def touch_activity(self) -> None:
        self.last_activity = time.monotonic()

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"voice-agent-{self.guild.id}")

    async def stop(self) -> None:
        self.stop_event.set()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        await self._cleanup()

    async def _cleanup(self) -> None:
        self.audio_source.stop()
        if self.vc:
            try:
                if self.vc.is_listening():
                    self.vc.stop_listening()
            except Exception:
                pass
            try:
                if self.vc.is_playing():
                    self.vc.stop()
            except Exception:
                pass
            try:
                if self.vc.is_connected():
                    await self.vc.disconnect(force=True)
            except Exception:
                pass
            self.vc = None

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            existing_vc = self.guild.voice_client
            if existing_vc:
                await existing_vc.disconnect(force=True)

            self.vc = await self.channel.connect(cls=voice_recv.VoiceRecvClient)

            try:
                await self.guild.change_voice_state(
                    channel=self.channel,
                    self_mute=False,
                    self_deaf=False,
                )
            except discord.HTTPException as e:
                logger.warning(f"[VoiceAgent] Could not update voice state: {e}")

            def _after_play(err: Optional[Exception]) -> None:
                if err:
                    logger.error(f"[VoiceAgent AUDIO] Playback error: {err}", exc_info=True)

            self.vc.play(self.audio_source, after=_after_play)

            def _on_user_speech() -> None:
                self.touch_activity()
                self._last_user_voice_at = time.perf_counter()
                self._awaiting_first_ai_byte = True

            # Listen strictly to the target user (with DAVE decryption via davey 0.1.7)
            sink = TargetUserSink(
                target_user_id=self.target_member.id,
                loop=loop,
                audio_queue=self.audio_queue,
                on_speech=_on_user_speech,
            )
            await voice_recv_dave.listen(self.vc, sink)

            me_voice = self.guild.me.voice if self.guild.me else None
            logger.info(
                f"[VoiceAgent] Connected to #{self.channel.name} "
                f"(discord.py={discord.__version__}, self_mute={getattr(me_voice, 'self_mute', None)}, "
                f"server_mute={getattr(me_voice, 'mute', None)}, opus_loaded={discord.opus.is_loaded()})"
            )

            # Reuse the cog's persistent Gemini Live connection (saves RPD/session quota).
            # If the server closed an idle session (1008 inactivity), transparently reconnect once.
            greeting = (
                f"From the username '{self.clean_name}', pick the single best short name "
                f"and pronounce it naturally in English. "
                f"Greet the user warmly right now in one short line: "
                f"'Hey <name>, how can I help you?'"
            )
            session = None
            for attempt in range(2):
                session = await self.get_live_session(self.clean_name)
                try:
                    await session.send_client_content(
                        turns=types.Content(
                            role="user", parts=[types.Part.from_text(text=greeting)]
                        ),
                        turn_complete=True,
                    )
                    break
                except Exception as exc:
                    if attempt == 0 and (
                        "inactivity" in str(exc).lower()
                        or "1008" in str(exc)
                        or "closed" in str(exc).lower()
                    ):
                        logger.info("[VoiceAgent] Stale Gemini session closed — reconnecting once.")
                        await self.on_live_broken()
                        continue
                    raise

            self.touch_activity()

            async def send_audio() -> None:
                # Discord stops sending UDP packets the moment the user stops talking.
                # Pump trailing 20 ms silence frames so Gemini's server-side VAD detects
                # end-of-speech promptly instead of hanging until the next packet arrives.
                silence_sent = TRAILING_SILENCE_FRAMES
                while not self.stop_event.is_set():
                    try:
                        chunk = await asyncio.wait_for(self.audio_queue.get(), timeout=0.025)
                        silence_sent = 0
                        await session.send_realtime_input(
                            audio=types.Blob(
                                data=chunk,
                                mime_type=f"audio/pcm;rate={GEMINI_INPUT_RATE}",
                            )
                        )
                    except asyncio.TimeoutError:
                        if silence_sent < TRAILING_SILENCE_FRAMES:
                            silence_sent += 1
                            await session.send_realtime_input(
                                audio=types.Blob(
                                    data=GEMINI_SILENCE_20MS,
                                    mime_type=f"audio/pcm;rate={GEMINI_INPUT_RATE}",
                                )
                            )

            async def receive_audio() -> None:
                while not self.stop_event.is_set():
                    async for response in session.receive():
                        if self.stop_event.is_set():
                            return

                        server_content = response.server_content
                        if server_content:
                            if server_content.interrupted:
                                self.audio_source.clear()
                                self.touch_activity()
                                logger.debug("[VoiceAgent] Barge-in detected — cleared output buffer.")
                                continue

                            if server_content.model_turn:
                                for part in server_content.model_turn.parts:
                                    if part.inline_data and part.inline_data.data:
                                        if self._awaiting_first_ai_byte and self._last_user_voice_at:
                                            latency_ms = (time.perf_counter() - self._last_user_voice_at) * 1000
                                            logger.debug(f"[VoiceAgent LATENCY] {latency_ms:.0f} ms")
                                            self._awaiting_first_ai_byte = False
                                        self.touch_activity()
                                        pcm_48k = gemini_pcm_to_discord_pcm(
                                            part.inline_data.data
                                        )
                                        self.audio_source.write(pcm_48k)

                            if (
                                server_content.input_transcription
                                and server_content.input_transcription.text
                            ):
                                self.touch_activity()
                                logger.debug(
                                    f"[VoiceAgent YOU] {server_content.input_transcription.text}"
                                )

                            if (
                                server_content.output_transcription
                                and server_content.output_transcription.text
                            ):
                                self.touch_activity()
                                logger.debug(
                                    f"[VoiceAgent AI] {server_content.output_transcription.text}"
                                )

                            if server_content.turn_complete:
                                self.touch_activity()

                        if response.tool_call:
                            fn_responses = []
                            leave_requested = False
                            for fc in response.tool_call.function_calls:
                                logger.debug(
                                    f"[VoiceAgent TOOL] {fc.name} args={dict(fc.args or {})}"
                                )
                                if fc.name == "leave_vc":
                                    leave_requested = True
                                fn_responses.append(
                                    types.FunctionResponse(
                                        id=fc.id,
                                        name=fc.name,
                                        response={"status": "ok"},
                                    )
                                )
                            await session.send_tool_response(
                                function_responses=fn_responses
                            )

                            if leave_requested:
                                async def delayed_leave() -> None:
                                    await asyncio.sleep(2.0)
                                    while self.audio_source.is_speaking():
                                        await asyncio.sleep(0.1)
                                    await asyncio.sleep(0.3)
                                    self.stop_event.set()

                                asyncio.create_task(delayed_leave())

            async def inactivity_watchdog() -> None:
                while not self.stop_event.is_set():
                    await asyncio.sleep(0.5)
                    if self.audio_source.is_speaking():
                        self.touch_activity()
                        continue
                    idle = time.monotonic() - self.last_activity
                    if idle >= self.timeout_sec:
                        logger.info(
                            f"[VoiceAgent] No input for {idle:.1f}s in "
                            f"#{self.channel.name} — leaving VC (keeping Gemini session alive)."
                        )
                        self.stop_event.set()
                        return

            tasks = [
                asyncio.create_task(send_audio()),
                asyncio.create_task(receive_audio()),
                asyncio.create_task(inactivity_watchdog()),
            ]
            try:
                await self.stop_event.wait()
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[VoiceAgent] Session error in guild {self.guild.id}: {e}", exc_info=True)
            await self.on_live_broken()
        finally:
            await self._cleanup()
            self.on_done(self.guild.id)


def _is_quota_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(tok in msg for tok in ("quota", "1011", "429", "resource_exhausted", "rate limit"))


class VoiceAgent(commands.Cog):
    """Gemini Live voice agent (discord.py 2.7.1 + davey 0.1.7, zero patches)."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.sessions: dict[int, VoiceAgentSession] = {}
        self._live_lock = asyncio.Lock()
        self._live_cm = None
        self._live_session = None
        self._models: list[str] = []
        for m in [config.GEMINI_LIVE_MODEL, *config.GEMINI_LIVE_FALLBACK_MODELS]:
            if m and m not in self._models:
                self._models.append(m)
        self._active_model_idx: int = 0

    def _get_target_user_id(self) -> int:
        return config.VOICE_AGENT_USER_ID or config.TARGET_ID

    def _on_session_done(self, guild_id: int) -> None:
        self.sessions.pop(guild_id, None)

    async def _dm_target_user(self, message: str) -> None:
        target_id = self._get_target_user_id()
        if not target_id:
            return
        try:
            user = self.bot.get_user(target_id) or await self.bot.fetch_user(target_id)
            if user:
                await user.send(message)
        except Exception as e:
            logger.warning(f"[VoiceAgent] Could not DM target user: {e}")

    async def _get_or_create_live_session(self, clean_name: str):
        async with self._live_lock:
            if self._live_session is not None:
                logger.info("[VoiceAgent] Reusing existing persistent Gemini Live session.")
                return self._live_session

            if not config.GEMINI_API_KEY:
                raise RuntimeError("No GEMINI_API_KEY configured.")

            while True:
                model_name = self._models[self._active_model_idx]

                client = genai.Client(
                    api_key=config.GEMINI_API_KEY,
                    http_options=types.HttpOptions(
                        api_version="v1beta",
                        base_url="https://generativelanguage.googleapis.com",
                    ),
                )

                system_prompt = (
                    f"{VOICE_AGENT_SYSTEM_PROMPT}\n\n"
                    f"You are speaking exclusively with {clean_name}. "
                    f"Pick the single best short name from '{clean_name}', "
                    f"pronounce it cleanly in English, and always call them by that single name."
                )

                live_config = types.LiveConnectConfig(
                    response_modalities=["AUDIO"],
                    system_instruction=types.Content(
                        parts=[types.Part.from_text(text=system_prompt)]
                    ),
                    tools=GEMINI_TOOLS,
                    speech_config=types.SpeechConfig(
                        voice_config=types.VoiceConfig(
                            prebuilt_voice_config=types.PrebuiltVoiceConfig(
                                voice_name=config.GEMINI_VOICE
                            )
                        )
                    ),
                    thinking_config=types.ThinkingConfig(
                        thinking_level=types.ThinkingLevel.MINIMAL
                    ),
                    realtime_input_config=types.RealtimeInputConfig(
                        automatic_activity_detection=types.AutomaticActivityDetection(
                            start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_HIGH,
                            end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_LOW,
                            prefix_padding_ms=100,
                            silence_duration_ms=500,
                        )
                    ),
                    input_audio_transcription=types.AudioTranscriptionConfig(),
                    output_audio_transcription=types.AudioTranscriptionConfig(),
                )

                logger.info(
                    f"[VoiceAgent] Opening persistent Gemini Live session "
                    f"({model_name}, voice={config.GEMINI_VOICE})"
                )
                cm = client.aio.live.connect(model=model_name, config=live_config)
                try:
                    session = await cm.__aenter__()
                    self._live_cm = cm
                    self._live_session = session
                    return session
                except Exception as exc:
                    if _is_quota_error(exc) and self._active_model_idx + 1 < len(self._models):
                        self._active_model_idx += 1
                        next_model = self._models[self._active_model_idx]
                        logger.warning(
                            f"[VoiceAgent] Quota hit on {model_name} — "
                            f"falling back to {next_model}."
                        )
                        await self._dm_target_user("quota limit hit, falling to backup model")
                        continue
                    raise

    async def _reset_live_session(self) -> None:
        async with self._live_lock:
            cm = self._live_cm
            self._live_cm = None
            self._live_session = None
            if cm is not None:
                try:
                    await cm.__aexit__(None, None, None)
                except Exception:
                    pass

    async def cog_unload(self) -> None:
        for session in list(self.sessions.values()):
            await session.stop()
        self.sessions.clear()
        await self._reset_live_session()

    async def _start_agent_for(self, target, author: discord.Member, guild: discord.Guild) -> None:
        target_id = self._get_target_user_id()
        if not target_id or author.id != target_id:
            await target.reply("sorry honey i aint available for you")
            return

        if not config.GEMINI_API_KEY:
            await target.reply("⚠️ `GEMINI_API_KEY` is not set in `.env`.")
            return

        if not author.voice or not author.voice.channel:
            await target.reply("join a vc honey")
            return

        old_session = self.sessions.pop(guild.id, None)
        if old_session:
            await old_session.stop()

        session = VoiceAgentSession(
            bot=self.bot,
            guild=guild,
            channel=author.voice.channel,
            target_member=author,
            get_live_session=self._get_or_create_live_session,
            on_live_broken=self._reset_live_session,
            on_done=self._on_session_done,
        )
        self.sessions[guild.id] = session
        session.start()

    @commands.command(name="agent")
    async def agent_cmd(self, ctx: commands.Context) -> None:
        """Summon the Gemini Live voice agent (zagent / z agent)."""
        if not ctx.guild or not isinstance(ctx.author, discord.Member):
            return
        await self._start_agent_for(ctx, ctx.author, ctx.guild)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Also support 'z agent' with a space when COMMAND_PREFIX='z'."""
        if message.author.bot or not message.guild or not isinstance(message.author, discord.Member):
            return
        prefix = config.COMMAND_PREFIX.strip()
        if not prefix:
            return
        if message.content.strip().lower() == f"{prefix} agent".lower():
            await self._start_agent_for(message, message.author, message.guild)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(VoiceAgent(bot))

"""One call: the phone <-> Azure Voice Live, plus the Lumi tasks created during it.

Turn-taking rules that make waiting bearable in the car:
- tools answer instantly; real work is queued for Lumi and announced later;
- a finished result is announced only when the line is quiet (nobody speaking, audio drained);
- a chime precedes every announcement, which is spoken word for word (no paraphrase);
- if the driver talks over the voice, the phone flushes its playback at once (barge-in).
"""
from __future__ import annotations

import array
import asyncio
import base64
import json
import logging
import math
import time
from collections import deque
from datetime import datetime
from typing import Protocol

import aiohttp

from . import voice
from .tasks import FINISHED, Task, TaskStore

log = logging.getLogger("jarvis.call")
OUT_RATE = 24000  # Voice Live output: PCM16 mono
now = time.monotonic
LISTENER = {
    "listening": "Lumi is listening on the PC.",
    "busy": "Lumi is busy on the PC; new requests go out as soon as it is free.",
    "off": "Lumi is not listening on the PC right now: requests stay queued. Tell the user if you create one.",
}


def _chime() -> bytes:
    """Two rising notes before every announcement, so the driver knows a result is coming."""
    pcm = array.array("h")
    for freq, dur in ((880.0, 0.14), (1318.5, 0.32)):
        for i in range(int(OUT_RATE * dur)):
            t = i / OUT_RATE
            env = min(1.0, t / 0.008, (dur - t) / 0.05) * math.exp(-5 * t)
            pcm.append(int(7000 * env * math.sin(2 * math.pi * freq * t)))
    return pcm.tobytes()


CHIME = _chime()


class Link(Protocol):
    """The caller's device: a web page in this sketch, a native Lumi client later."""

    async def send_audio(self, pcm: bytes) -> None: ...
    async def send_event(self, ev: dict) -> None: ...
    async def close(self) -> None: ...


class CallSession:
    def __init__(self, cfg: dict, store: TaskStore, tokens: voice.TokenProvider, http: aiohttp.ClientSession,
                 link: Link, input_rate: int = 16000):
        self.cfg, self.store, self.tokens, self.http, self.link = cfg, store, tokens, http, link
        self.input_rate = input_rate
        self.vl: aiohttp.ClientWebSocketResponse | None = None
        self._send_lock = asyncio.Lock()
        self.ready = asyncio.Event()
        self.closed = asyncio.Event()
        self._loops: list[asyncio.Task] = []
        # turn state
        self.user_speaking = False
        self.response_active = False
        self.response_requested_at = 0.0
        self.response_had_audio = False
        self.response_calls: list[dict] = []
        self.playback_until = 0.0
        self.client_playing = False
        self.last_speech_end = 0.0
        self.delivering: Task | None = None
        self.hangup_at_end = False
        self.instructions_dirty = False
        self.greeted = False
        self.history: deque[tuple[str, str]] = deque(maxlen=16)

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        self.store.listeners.add(self._on_task_change)
        self.vl = await voice.connect(self.http, self.cfg, await self.tokens.get())
        await self._vl_send({"type": "session.update",
                             "session": voice.session_config(self.cfg, self._instructions(), self.input_rate)})
        self._loops = [asyncio.create_task(self._vl_loop()), asyncio.create_task(self._ticker())]

    async def close(self, reason: str) -> None:
        if self.closed.is_set():
            return
        self.closed.set()
        self.store.listeners.discard(self._on_task_change)
        if self.delivering is not None:
            self.delivering.delivered = False  # cut off mid-announcement: announce it again next call
        log.info("call ended: %s", reason)
        me = asyncio.current_task()
        for loop in self._loops:
            if loop is not me:
                loop.cancel()
        if self.vl is not None and not self.vl.closed:
            await self.vl.close()
        await self.link.close()

    async def _vl_loop(self) -> None:
        async for msg in self.vl:
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    await self._on_vl_event(json.loads(msg.data))
                except Exception:
                    log.exception("Voice Live event handling failed")
            elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                break
        if not self.closed.is_set():  # no reconnect in this sketch: the call ends with the voice session
            await self.link.send_event({"type": "error", "message": "Voice service disconnected"})
            await self.close("voice service closed")

    # ------------------------------------------------------------------ phone -> us
    async def feed_audio(self, pcm: bytes) -> None:
        if self.ready.is_set():
            await self._vl_send({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode()})

    async def client_command(self, ev: dict) -> None:
        kind = ev.get("type")
        if kind == "playback":  # the phone reports when its speaker has really gone quiet
            self.client_playing = bool(ev.get("playing"))
            if not self.client_playing:
                self.playback_until = min(self.playback_until, now())
        elif kind == "text" and ev.get("text"):  # typed turn, for tests without a microphone
            text = str(ev["text"])[:2000]
            self.history.append(("user", text))
            self.last_speech_end = now()
            await self._vl_send({"type": "conversation.item.create", "item": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}})
            await self._request_response()
        elif kind == "hangup":
            await self.close("caller hung up")

    # ------------------------------------------------------------------ Voice Live -> us
    async def _on_vl_event(self, ev: dict) -> None:
        kind = ev.get("type", "")
        if kind == "session.updated" and not self.ready.is_set():
            self.ready.set()
            await self._greet()
        elif kind == "input_audio_buffer.speech_started":
            self.user_speaking = True
            self.hangup_at_end = False  # the driver is talking again: don't hang up on them
            if self.playback_until > now() or self.client_playing or self.response_active:
                await self.link.send_event({"type": "clear"})  # barge-in: stop talking at once
            self.playback_until = now()
            await self._state("listening")
        elif kind == "input_audio_buffer.speech_stopped":
            self.user_speaking = False
            self.last_speech_end = now()
            await self._state("thinking")
        elif kind == "conversation.item.input_audio_transcription.completed":
            await self._caption("user", ev.get("transcript"))
        elif kind == "response.created":
            self.response_active = True
            self.response_requested_at = 0.0
            self.response_had_audio = False
            self.response_calls = []
        elif kind.endswith("audio.delta") and ev.get("delta"):
            if not self.response_had_audio:
                self.response_had_audio = True
                await self._state("speaking")
            await self._send_audio(base64.b64decode(ev["delta"]))
        elif kind.endswith("audio_transcript.done"):
            await self._caption("assistant", ev.get("transcript"))
        elif kind == "response.output_item.done" and (ev.get("item") or {}).get("type") == "function_call":
            self.response_calls.append(ev["item"])
        elif kind == "response.done":
            self.response_active = False
            await self._finish_response(ev.get("response") or {})
        elif kind == "error":
            err = ev.get("error") or {}
            log.warning("Voice Live error: %s", err)
            self.response_requested_at = 0.0
            if self.delivering and "active" in f"{err.get('code')} {err.get('message')}":
                self.delivering.delivered = False  # collided with another response: retry later
                self.delivering = None

    async def _finish_response(self, resp: dict) -> None:
        status = resp.get("status")
        calls, self.response_calls = self.response_calls, []
        followup = False
        for call in calls:
            try:
                out, policy = self._run_tool(call.get("name", ""), json.loads(call.get("arguments") or "{}"))
            except Exception as e:
                out, policy = {"error": str(e)}, "always"
            await self._vl_send({"type": "conversation.item.create", "item": {
                "type": "function_call_output", "call_id": call.get("call_id"),
                "output": json.dumps(out, ensure_ascii=False)}})
            followup |= policy == "always" or (policy == "if_silent" and not self.response_had_audio)
        self.delivering = None
        if self.user_speaking:
            return
        if self.hangup_at_end:
            if not self.response_had_audio:
                await self._say("Bye, drive safe!")
            return
        if calls and followup and status == "completed":
            await self._request_response()
        elif status == "failed":
            log.warning("response failed: %s", resp.get("status_details"))
        if not self.response_requested_at:
            await self._state("listening")

    # ------------------------------------------------------------------ tools
    def _run_tool(self, name: str, args: dict) -> tuple[dict, str]:
        """Every tool answers instantly. Returns (output for the model, follow-up: always | if_silent | never)."""
        if name == "ask_lumi":
            request = str(args.get("request") or "").strip()
            if not request:
                return {"error": "empty request"}, "always"
            topic = " ".join(str(args.get("topic") or "").split())[:60]
            context = "\n".join(f"{'User' if role == 'user' else 'Voice'}: {text}"
                                for role, text in list(self.history)[-8:])
            task = self.store.create(request, topic, context)
            status = {"listening": "sent to Lumi", "busy": "queued, Lumi is finishing something else",
                      "off": "queued: Lumi is not listening right now"}[self.store.listener_state()]
            return {"task": task.id, "status": status}, "if_silent"
        if name == "task_status":
            pending = [{"task": t.id, "topic": t.topic, "request": t.request[:160], "progress": t.note,
                        "eta_s": t.eta_s} for t in self.store.active()]
            return {"lumi": LISTENER[self.store.listener_state()], "pending": pending,
                    "results_not_announced": len(self.store.undelivered())}, "always"
        if name == "reread_result":
            if args.get("task") is not None:
                task = self.store.tasks.get(int(args["task"]))
            else:
                done = [t for t in self.store.tasks.values() if t.status in FINISHED]
                task = max(done, key=lambda t: t.finished or 0, default=None)
            if task is None:
                return {"error": "no result found"}, "always"
            if task.status in FINISHED and not task.delivered:
                self.store.mark_delivered(task)
            return {"task": task.id, "topic": task.topic, "status": task.status, "request": task.request,
                    "speech": task.speech, "details": (task.details or "")[:3000], "progress": task.note}, "always"
        if name == "cancel_task":
            task = self.store.cancel(int(args["task"]))
            return {"task": args["task"], "status": task.status if task else "not found"}, "if_silent"
        if name == "hang_up":
            self.hangup_at_end = True
            return {"ok": True}, "never"
        return {"error": f"unknown tool {name}"}, "always"

    # ------------------------------------------------------------------ speaking
    async def _greet(self) -> None:
        self.greeted = True
        if self.store.listener_state() == "off":
            text = "Hi. Heads-up: Lumi isn't listening on the PC, so I'll keep your requests queued."
        else:
            text = "Hi, I'm listening."
        n = len(self.store.undelivered())
        if n:
            text += f" {n} result{'s' if n > 1 else ''} waiting."
        await self._say(text)

    async def _deliver(self, task: Task) -> None:
        self.delivering = task
        self.store.mark_delivered(task)
        await self._add_system(
            f"LUMI RESULT for task {task.id} \"{task.topic}\" ({task.status}). Request: {task.request}\n"
            f"Sentence just read to the user: {task.speech}\n"
            f"Details for follow-up questions (do not read them out):\n{(task.details or '(none)')[:2500]}")
        await self._send_audio(CHIME)
        await self._say(task.speech or "Lumi is done; the details are on screen.")

    async def _say(self, text: str) -> None:
        """Speaks an exact sentence (no paraphrase by the model); it also joins the conversation."""
        await self._request_response({"pre_generated_assistant_message": {
            "type": "message", "role": "assistant", "content": [{"type": "text", "text": text}]}})

    async def _request_response(self, response: dict | None = None) -> None:
        self.response_requested_at = now()
        await self._vl_send({"type": "response.create", **({"response": response} if response else {})})
        await self._state("thinking")

    async def _add_system(self, text: str) -> None:
        await self._vl_send({"type": "conversation.item.create", "item": {
            "type": "message", "role": "system", "content": [{"type": "input_text", "text": text}]}})

    async def _send_audio(self, pcm: bytes) -> None:
        self.playback_until = max(self.playback_until, now()) + len(pcm) / (OUT_RATE * 2)
        await self.link.send_audio(pcm)

    # ------------------------------------------------------------------ background
    def _quiet(self, t: float) -> bool:
        """Nobody is talking and nothing is playing or about to: a result can be announced."""
        return (self.ready.is_set() and not self.user_speaking and not self.response_active
                and not self.response_requested_at and self.delivering is None and not self.client_playing
                and t > self.playback_until + 0.8 and t - self.last_speech_end > 1.2)

    async def _ticker(self) -> None:
        while not self.closed.is_set():
            await asyncio.sleep(0.25)
            try:
                await self._tick()
            except Exception:
                log.exception("tick failed")

    async def _tick(self) -> None:
        t = now()
        if self.response_requested_at and t - self.response_requested_at > 10:
            self.response_requested_at = 0.0  # the response never started: don't block the line
        if self.delivering is not None and not self.response_active and not self.response_requested_at:
            self.delivering = None  # its response failed before starting
        if not self._quiet(t):
            return
        if self.hangup_at_end:
            await self.link.send_event({"type": "hangup"})
            await self.close("hung up by voice")
            return
        if self.instructions_dirty:  # keep the model's view of pending tasks current
            self.instructions_dirty = False
            await self._vl_send({"type": "session.update", "session": {"instructions": self._instructions()}})
        pending = self.store.undelivered()
        if pending and self.greeted:
            await self._deliver(pending[0])

    def _on_task_change(self, task: Task) -> None:
        self.instructions_dirty = True

    # ------------------------------------------------------------------ helpers
    def _instructions(self) -> str:
        lines = [f"- Now: {datetime.now().astimezone():%A %d %B %Y, %H:%M} (the user's local time).",
                 f"- {LISTENER[self.store.listener_state()]}"]
        for t in sorted(self.store.active(), key=lambda x: x.id):
            lines.append(f"- Pending task {t.id} \"{t.topic}\": {t.request[:140]}" + (f" ({t.note})" if t.note else ""))
        n = len(self.store.undelivered())
        if n:
            lines.append(f"- {n} result(s) ready, announced automatically as soon as the line is quiet.")
        return voice.PERSONA + "\n\n# Live state\n" + "\n".join(lines)

    async def _caption(self, role: str, text: str | None) -> None:
        text = (text or "").strip()
        if text:
            self.history.append((role, text))
            await self.link.send_event({"type": "caption", "role": role, "text": text})

    async def _state(self, state: str) -> None:
        await self.link.send_event({"type": "state", "state": state})

    async def _vl_send(self, ev: dict) -> None:
        if self.vl is not None and not self.vl.closed:
            async with self._send_lock:
                await self.vl.send_str(json.dumps(ev, ensure_ascii=False))

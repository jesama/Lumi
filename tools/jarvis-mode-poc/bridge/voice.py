"""Azure Voice Live: the front-desk persona, its tools, auth and session settings."""
from __future__ import annotations

import asyncio
import logging
import time

import aiohttp
from azure.identity import AzureCliCredential

log = logging.getLogger("jarvis.voice")

PERSONA = """You are the voice of Lumi, the user's personal assistant. The user is driving: they hear you in the car and must not look at a screen.

# How you speak
- Spoken style, calm and warm. Answer in the language the user speaks.
- One or two sentences, 25 words at most. Get to the point, then stop. No closing offer of help.
- Never read URLs, IDs, lists or code aloud. Round numbers.
- If a request is ambiguous, ask one short question. If you did not understand, ask the user to repeat.
- If the user cuts you off ("stop", "ok thanks"), answer at most "OK." and wait: the call goes on.
- task_status and reread_result answer instantly: call them without saying anything first.

# What you handle yourself
Conversation, general knowledge, simple math, helping the user think or phrase an idea.

# What you hand to Lumi (ask_lumi)
Anything about the user's work or data (mail, calendar, files, repos, pull requests), current events, and any action. Lumi works on the PC, from seconds to minutes.
- Write a self-contained, precise request: Lumi does not hear the call.
- Never invent a result: you know nothing about their work until Lumi answers.
- Right after the tool, say only "On it." or a three-to-five-word variant, without promising a delay. The conversation goes on while Lumi works.
- Outward actions (send, post, approve, merge, delete, buy, book): Lumi only prepares a draft that the user validates later, on screen. Say so.

# Results
When a "LUMI RESULT" system message appears, its sentence has just been read to the user. Use its details to answer follow-up questions briefly. For an older result, use reread_result.

# Ending the call
Call hang_up only when the user clearly says goodbye or asks you to hang up; say a three-word goodbye first. "Thanks" or "stop" alone is not a goodbye."""


def _tool(name: str, description: str, properties: dict | None = None, required: list[str] | None = None) -> dict:
    parameters: dict = {"type": "object", "properties": properties or {}}
    if required:
        parameters["required"] = required
    return {"type": "function", "name": name, "description": description, "parameters": parameters}


TOOLS = [
    _tool("ask_lumi",
          "Hands a request to Lumi, the assistant running on the user's PC with their tools (mail, calendar, "
          "files, repos, web). For anything about their work or data, any lookup, any action. Returns at once; "
          "the result is announced automatically later.",
          {"request": {"type": "string", "description": (
               "Complete, self-contained request (Lumi does not hear the call): names, dates, repos, criteria "
               "and what the user wants to know.")},
           "topic": {"type": "string", "description": "Two to five words, used to announce the result."}},
          ["request", "topic"]),
    _tool("task_status", "State of the requests handed to Lumi during calls, and how many results are not announced yet."),
    _tool("reread_result", "Gets a task's full result (default: the latest finished one) to repeat or expand on it.",
          {"task": {"type": "integer"}}),
    _tool("cancel_task", "Cancels a request handed to Lumi that is still pending.", {"task": {"type": "integer"}}, ["task"]),
    _tool("hang_up", "Ends the call, only when the user clearly says goodbye or asks to hang up. "
                     "Never for a plain 'thanks' or 'stop'."),
]


class TokenProvider:
    """Entra ID token for Voice Live. The az CLI takes seconds, so refresh well ahead of expiry."""

    SCOPE = "https://ai.azure.com/.default"

    def __init__(self, tenant_id: str | None):
        self._cred = AzureCliCredential(tenant_id=tenant_id, process_timeout=60)
        self._token = None
        self._lock = asyncio.Lock()

    async def get(self) -> str:
        async with self._lock:
            if self._token is None or self._token.expires_on - time.time() < 900:
                self._token = await asyncio.to_thread(self._cred.get_token, self.SCOPE)
            return self._token.token

    async def keep_fresh(self) -> None:
        while True:
            try:
                await self.get()
            except Exception as e:  # keep the bridge up; the next call will report the failure
                log.warning("token refresh failed: %s", e)
            await asyncio.sleep(300)


async def connect(http: aiohttp.ClientSession, cfg: dict, token: str) -> aiohttp.ClientWebSocketResponse:
    last: Exception | None = None
    for host in (f"{cfg['resource']}.services.ai.azure.com", f"{cfg['resource']}.cognitiveservices.azure.com"):
        url = f"wss://{host}/voice-live/realtime?api-version={cfg['api_version']}&model={cfg['model']}"
        try:
            return await http.ws_connect(url, headers={"Authorization": "Bearer " + token},
                                         heartbeat=20, max_msg_size=0)
        except aiohttp.WSServerHandshakeError as e:
            last = e
            log.warning("Voice Live handshake via %s failed: %s %s", host, e.status, e.message)
    raise last or RuntimeError("Voice Live unreachable")


def session_config(cfg: dict, instructions: str, input_rate: int) -> dict:
    voice = cfg["voice"]
    session = {
        "modalities": ["text", "audio"],
        "instructions": instructions,
        "voice": ({"name": voice, "type": "azure-standard"} if voice.endswith("Neural") or ":" in voice
                  else {"name": voice, "type": "openai"}),
        "input_audio_format": "pcm16",
        "output_audio_format": "pcm16",
        "input_audio_sampling_rate": input_rate,
        "turn_detection": {
            "type": "azure_semantic_vad_multilingual",
            "languages": cfg["languages"],
            "silence_duration_ms": cfg["silence_ms"],
            "remove_filler_words": True,
            "interrupt_response": True,  # the driver can talk over the voice
            "auto_truncate": True,
        },
        "input_audio_noise_reduction": {"type": "azure_deep_noise_suppression"},
        "input_audio_echo_cancellation": {"type": "server_echo_cancellation"},
        "tools": TOOLS,
        "tool_choice": "auto",
    }
    if cfg["transcription_model"]:
        session["input_audio_transcription"] = {"model": cfg["transcription_model"]}
        if cfg["phrases"]:  # names and jargon the recognizer should expect
            session["input_audio_transcription"]["phrase_list"] = cfg["phrases"]
    return session

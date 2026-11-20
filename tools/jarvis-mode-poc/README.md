# Jarvis mode - proof of concept

Refs #56. A hands-free way to work with Lumi while driving: you talk to a realtime voice on your phone.
Anything that needs your data, your tools or an action is handed to Lumi on the PC, and the result is
announced as soon as it is ready, while the conversation goes on.

This folder sketches the **direction and the architecture** only. It is not wired into the Lumi build,
keeps everything in memory, and holds just what is needed to run the loop end to end.

## How it works

```mermaid
sequenceDiagram
    participant Phone as Phone (web page)
    participant Bridge as Bridge (Python, on the PC)
    participant Voice as Azure Voice Live
    participant Lumi as Lumi (dispatcher chat)
    Phone->>Bridge: microphone audio (WebSocket)
    Bridge->>Voice: audio, persona and tools
    Voice-->>Phone: spoken answers, relayed by the bridge
    Voice->>Bridge: ask_lumi(request)
    Bridge-->>Voice: queued, instantly ("On it")
    Lumi->>Bridge: wait for requests (script job, long-poll)
    Bridge-->>Lumi: request and call context
    Note over Lumi: does the work, or delegates to a worker chat
    Lumi->>Bridge: result (one spoken sentence and details)
    Note over Bridge: waits until the line is quiet
    Bridge-->>Phone: chime, then the sentence word for word
```

## Key ideas

- **Two speeds.** The realtime voice answers in about a second and never blocks. It handles the
  conversation itself and hands anything about your work, your data or any action to Lumi (`ask_lumi`),
  which may take seconds or minutes.
- **Speak only when the line is quiet.** A result is announced once nobody is talking and the phone's
  speaker has drained, after a short chime. The sentence is spoken word for word
  (`pre_generated_assistant_message`), so the voice cannot paraphrase it wrong; the details stay in its
  context for follow-up questions.
- **Barge-in.** When the driver starts talking, the bridge tells the phone to flush its audio at once.
- **A spoken contract for results.** Lumi answers with one short sentence plus markdown details; the API
  rejects links and anything over 45 words.
- **Driving-safe by default.** Lumi works read-only; outward actions (send, merge, delete, buy...) become
  drafts to validate later on screen.
- **Small exposed surface.** Only the phone page is exposed, behind a shared-secret link. The API Lumi
  uses stays on loopback. Voice Live is reached with Entra ID through the Azure CLI, no API key.

## Files

| Path | Role |
|---|---|
| `bridge/call.py` | One call: turn-taking, tools, announcing results when the line is quiet |
| `bridge/voice.py` | Voice Live persona, tools, auth and session settings |
| `bridge/tasks.py` | In-memory queue of requests and results between the voice and Lumi |
| `bridge/server.py` | Public app (call page and WebSocket) and private app (Lumi API) |
| `bridge/config.py` | Settings from `JARVIS_*` environment variables |
| `web/` | Phone page: microphone capture, playback with instant flush, wake lock |
| `lumi/DISPATCHER.md` | Rules for the Lumi chat that takes the requests |
| `lumi/wait-request.ps1` | Script job: waits for requests, then exits to wake that chat |
| `lumi/post-result.ps1` | How Lumi posts a spoken result or a progress note |

## Try it

Needs Python 3.11+, the Azure CLI signed in, and an Azure AI Foundry resource with Voice Live.

1. `pip install -r requirements.txt`
2. Set `JARVIS_VOICE_RESOURCE` (and `JARVIS_TENANT_ID` if needed). Other settings are in `bridge/config.py`.
3. Run `python -m bridge` from this folder. It prints the phone link path, with its secret.
4. Expose only the public port (8765 by default) over HTTPS, for example with a dev tunnel, and open
   `<tunnel URL>/call?k=<secret>` on the phone. Browsers only allow the microphone over HTTPS.
5. In Lumi, open a chat, give it `lumi/DISPATCHER.md`, and create the script job described there.
6. Tap Call and talk.

## Toward a native Lumi feature

| In this sketch | In Lumi |
|---|---|
| Python bridge and phone page | The remote server and the mobile web app (`LumiRemoteServer`, `RemoteDevTunnelHost`, `Lumi.Mobile.Browser`); the web app's `Permissions-Policy` would need `microphone=(self)` (`RemoteWebAppHandler`) |
| `ask_lumi`, then a script job that wakes a chat | Post the request straight into a chat, like the remote `send_message` action (`RemoteCommandRouter`) |
| `post-result.ps1` and the spoken contract | A dedicated Lumi tool that returns the sentence and the details to the call |
| Delegating long work | `manage_chats` background worker chats, as today |
| Telling the voice what Lumi is doing | The remote `chat-status` events |
| A result when no call is open | Phone notifications (`PhoneNotificationCenter`, `WebPush`) |
| Azure Voice Live | A realtime voice provider next to `VoiceInputService` |

## Left out on purpose

Reconnecting and recapping after a network drop, call logs, idle hang-up, a review screen for results
(cards, markdown, images), styling, unsolicited announcements, persistence, simulators and tests, and any
personal vocabulary or data. The full prototype has them and can share any piece that helps.

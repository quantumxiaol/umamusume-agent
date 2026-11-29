# TTS Pipeline

The active voice path produces Japanese character audio while keeping Chinese
dialogue as the visible subtitle. It deliberately keeps the MCP boundary:

```text
Dialogue / Director route
    -> VoiceService
    -> TTSMCPClient
    -> project-local TTS MCP Server
        -> JapaneseDialoguePreparer (OpenAI-compatible LLM)
        -> FishSpeechHttpClient
        -> external fish-tts-server
```

The original `IndexTTSMCPClient` remains in `tts/mcp_client.py` for
compatibility, but the active path uses `TTSMCPClient`.

## Request boundary

A TTS job is created only when all of the following are true:

- backend `ENABLE_TTS=true`;
- the frontend TTS switch was on when the user sent that turn;
- the generated event is a character reply with a non-empty `dialogue`;
- the reply passed structured-output validation and is not a
  `source_format=parse_error` fallback.

Trainer dialogue, trainer actions, environment events, narration, and character
`action` fields are never synthesized. Turning TTS on does not scan or backfill
older replies.

The submit request contains one current Chinese subtitle plus stable character
metadata, cast names, and public context events. It never mutates dialogue or
director history.

## Invalid replies and manual regeneration

Structured-output validation is the boundary between dialogue generation and
voice generation. If the roleplay model returns empty content, malformed JSON,
or a reply that still cannot be parsed after bounded repair, the dialogue layer
may expose a safe fallback with `source_format=parse_error`. That fallback is a
UI-visible error state, not an in-character line, and no TTS job is submitted
for it.

In director mode, a parse error also stops the remaining scheduled character
replies for that turn. This prevents a synthetic fallback from becoming a
shared scene fact or translation context for later speakers. The user can then
manually regenerate the latest failed character event.

Manual regeneration follows this sequence:

1. The browser stops polling and requests cancellation of the old event's TTS
   job, if one exists.
2. The backend regenerates only the latest public character reply and replaces
   it in place, keeping its event ID and sequence position.
3. The event revision increases, so the replacement uses an idempotency key
   such as `<event_id>:r<revision>` instead of reusing the old voice job.
4. A new TTS job is submitted only when the replacement passes validation and
   TTS was enabled for the regeneration request.
5. If the replacement is still `source_format=parse_error`, the event remains
   available for another manual attempt and no audio is synthesized.

Cancellation is best effort. Fish Speech may already be synthesizing or may
finish before the cancellation request arrives. In that case the old temporary
audio can exist until normal job cleanup, but it is detached from the current
event and the frontend never presents it as the replacement's audio.

## Translation and prefix reuse

`JapaneseDialoguePreparer` is intentionally narrow. It asks the model for only:

```json
{"subtitle_ja":"...","spoken_text_ja":"..."}
```

It must preserve meaning, persona, proper names, first-person wording, and
honorifics. The Fish Speech input comes only from validated `spoken_text_ja`.
The default output budget is 1024 tokens. HTTP 200 responses with empty content
are retried without provider JSON mode, `finish_reason=length` responses are
retried with a larger output budget, and malformed JSON receives bounded repair
turns. Failed attempts are removed from the persistent translation prefix.

Each `user_uuid + dialogue/scene thread + speaker` owns an append-only
translation thread. Single-character chat uses a stable per-character thread
key even when `/load_character` creates a new HTTP session; a director scene
uses its scene ID. The system prefix contains fixed rules, character card,
Japanese names, cast, reference text, and speaking constraints. Previously
unseen public events are appended in timeline order. When supported, the stable
prefix receives provider `cache_control` metadata.

The backend sends at most 64 recent timeline positions per utterance, advancing
the start by 48 positions when the window fills. The next request reuses the
new prefix. Repeated translations also rebuild the dynamic thread before it
would exceed 192 messages. Dialogue archives retain the complete story.

Idle translation threads and excess anonymous-browser threads are removed by
`TTS_TRANSLATION_THREAD_TTL_SECONDS` and `TTS_TRANSLATION_MAX_THREADS`.

Dialogue created while TTS was off may later appear only as translation context.
It is never submitted as a synthesis target.

## Asynchronous jobs

`tts_submit` returns immediately with a `job_id`. Jobs then move through:

```text
queued
  -> translating
  -> validating
  -> synthesizing
  -> downloading
  -> ready
```

`failed` and `cancelled` are terminal states. A bounded semaphore controls the
number of concurrent Fish Speech requests. Repeated submit calls for the same
`user_uuid + session + utterance + speaker` return the same job.

MCP tools:

- `tts_submit(request)`
- `tts_get_job(job_id, user_uuid)`
- `tts_cancel(job_id, user_uuid)`
- `tts_health()`

The FastAPI facade exposes job status, cancellation, and an owner-scoped audio
endpoint. Each request uses the private `X-User-Token` header. Public character
previews use `GET /audio?character=…` and serve the recording configured in the card.

## Audio and browser storage

The browser polls job status and shows a play button only after `ready`. It does
not autoplay. Local browser history stores only lightweight `job_id` and status
metadata; it never stores audio Blob/Base64 data or the short-lived audio URL.
On playback it fetches the job audio with its credential. The player releases
the temporary Blob URL after playback or when the message leaves the screen.

The frontend keeps polling through `queued`, `translating`, `validating`,
`synthesizing`, and `downloading`, and updates the same message card when the
job becomes `ready`. A page refresh is not required. If a poll is interrupted,
restoring the browser snapshot resumes status lookup from the stored `job_id`.

Audio is a temporary backend file under `outputs/tts_jobs/`. Job TTL cleanup
removes both the in-memory record and its file. Audio responses include
`Cache-Control: private, no-store`.
After the first download, the message button keeps a Blob URL in memory for
pause, resume and replay. A clip can finish playing and replay after the job
expires while its button stays mounted. Switching jobs or leaving the view
cancels pending downloads and releases the audio.

Hugging Face restarts lose in-memory jobs and temporary audio. The Chinese
conversation or public director timeline remains recoverable using the existing
browser snapshot behavior, but old audio is not regenerated automatically.

## Fish Speech contract

`FishSpeechHttpClient` follows the same HTTP shape used by
`umamusume-anime`:

- `GET /fishspeech/health`
- multipart `POST /fishspeech/tts/voice_clone`
- form fields include `text`, `format`, optional `ref_text`, output name, and
  generation options;
- the reference audio is uploaded as `ref_audio`;
- the returned audio URL/path is streamed into the temporary job file.

The default timeout is 900 seconds because synthesis can be much slower than the
dialogue API.

## Deployment

For local development, start the external Fish Speech service, then:

```bash
uv run python -m umamusume_agent.tts.mcp_server
uvicorn umamusume_agent.server.dialogue_server:app --host 0.0.0.0 --port 1111
```

The current production policy keeps both sides disabled:

```text
GitHub Pages: VITE_ENABLE_TTS=false
Hugging Face: ENABLE_TTS=false
```

TTS is currently local-development only. Locally, set `ENABLE_TTS=true`, keep
the frontend `VITE_ENABLE_TTS=true`, start the project-local MCP process, and
point `FISHSPEECH_BASE_URL` at the local Fish Speech service.

The Docker entrypoint can still auto-start the MCP process when both
`ENABLE_TTS=true` and `TTS_MCP_AUTOSTART=true`; this capability is retained for
local Docker testing or a future explicit production opt-in.

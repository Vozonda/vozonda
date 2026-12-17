# Podcast content engine

The content layer turns UTF-8 Markdown into planned podcast episodes, scripts,
coverage reports and, when a configured voice is available, audio. It uses the
existing API, web app and SQLite database, not a second service or job store.

## Modes and entry points

- **Full Content** inventories the source, plans episodes and checks script
  coverage against the source material.
- **Book Adaptation** adds a book charter, adaptation decisions and series
  memory. Cuts and merges are recorded rather than silently discarded.
- The web app's **content** screen (`#content`) starts, inspects and resumes runs.
  It displays provider simulation state, stages, artifacts and final audio.
- `vozonda-content`, or `python -m vozonda_api.podcast_content`, exposes the same
  workflow locally.

```bash
cd apps/api
python -m vozonda_api.podcast_content profiles
python -m vozonda_api.podcast_content providers
python -m vozonda_api.podcast_content run ../../input/sample-podcast-source.md --mode full --run-id example-full
python -m vozonda_api.podcast_content status example-full
python -m vozonda_api.podcast_content run ../../input/sample-podcast-source.md --mode full --run-id example-full --resume
```

Use `--mode book` for Book Adaptation, `--profile` to select an episode profile,
and `--json` for machine-readable results. CLI run exit code 0 includes both
`done` and `script_ready`; the latter does not mean audio was rendered.

## Configuration

Copy only the settings you need from [`.env.example`](../.env.example) into an
ignored environment file. Existing process environment values take precedence.
Never commit credentials, model files or generated output.

The writer defaults to **simulated**. This is a deterministic integration aid,
not a real language model or a writing-quality benchmark. For a real writer:

```dotenv
VOZONDA_CONTENT_LLM_STATE=external
VOZONDA_CONTENT_LLM_BASE=https://openrouter.ai/api/v1
VOZONDA_CONTENT_LLM_MODEL=<available-model-id>
VOZONDA_CONTENT_LLM_KEY_ENV=OPENROUTER_API_KEY
OPENROUTER_API_KEY=<your-key>
```

An OpenAI-compatible local endpoint can instead use `VOZONDA_CONTENT_LLM_STATE=local` with
`VOZONDA_CONTENT_LLM_BASE` pointing to that endpoint. There is no automatic paid
model fallback. Optional `VOZONDA_CONTENT_LLM_HEADERS` accepts a JSON object of
non-secret gateway headers; credentials belong in the named key variable.

For existing local Piper installations:

```dotenv
VOZONDA_CONTENT_TTS_ENGINE=piper
VOZONDA_CONTENT_TTS_STATE=local
VOZONDA_CONTENT_PIPER_MODEL=<absolute-path-to-existing-voice.onnx>
VOZONDA_CONTENT_PIPER_BINARY=<absolute-path-to-piper-executable>
VOZONDA_CONTENT_LANGUAGE=fa
```

Install the API's `tts-piper` extra if needed. The model and its configuration
must already be present. Discovery does not download models. FFmpeg is needed
for MP3 export. Windows also needs `tzdata` (install it separately if the
environment lacks it) and absolute Piper paths. This change does not update the
repository's dependency lock or its optional engine dependency versions.

`VOZONDA_CONTENT_DISABLED_TTS_PROVIDERS` excludes comma-separated provider ids
from discovery, automatic selection and explicit requests. Provider listings
distinguish installed, language-compatible and simulated capabilities; an
installed package alone does not prove that its model is available.

`VOZONDA_CONTENT_TTS_PRONUNCIATION` and
`VOZONDA_CONTENT_SPEAKER_PRONUNCIATIONS` accept JSON pronunciation dictionaries.
They affect speech only, not the published script or source spelling.

## HTTP API

Content routes follow the API's existing access and write-token policy.

| Method | Path | Purpose |
|---|---|---|
| GET | `/content/profiles` | Episode profiles |
| GET | `/content/providers` | TTS capabilities |
| GET | `/content/runs` | Persisted runs |
| POST | `/content/runs` | Queue a run using `mode` and `markdown` or `source_path` |
| GET | `/content/runs/{run_id}` | Run, stages and manifest |
| POST | `/content/runs/{run_id}/resume` | Resume the saved source and profile |
| GET | `/content/runs/{run_id}/artifacts/{key}` | Stored report or structured artifact |
| GET | `/content/runs/{run_id}/audio/{episode_id}` | QA-approved final audio |

File-based API input must be inside `VOZONDA_CONTENT_INPUT`. Submitted source
and selected profile are saved before background execution. Resume does not
depend on the original input file remaining available.

## Persistence and failure safety

- Runs and stages use namespaced `content_*` tables in `VOZONDA_DB`. They do
  not automatically publish feed episodes or RSS jobs.
- Queued work survives process restarts. Interrupted work becomes visible for
  explicit recovery. Content and core rendering share an execution semaphore.
- Writer calls reserve their request signature transactionally. Successful
  text responses are saved before later workflow work; unchanged requests can
  reuse the saved response.
- A timeout, cancellation or legacy completion without a saved answer can
  leave the writer result `UNKNOWN`. Resume must not send that request again:
  the remote provider may already have processed or billed it. Investigate the
  provider outcome rather than rename the run or blindly replay it.
- Empty, null and non-text writer answers are failures, not usable scripts.
- Stage and segment signatures invalidate stale caches. Artifacts are written
  atomically, and resume retains the original profile unless explicitly changed
  through a supported workflow.

Artifacts live under `VOZONDA_CONTENT_OUTPUT/content/<run-id>/`, including the
source snapshot, inventory, episode plans, scripts, source packs, coverage and
`report.md`. Book runs also retain charter, decisions and series memory.

## Audio and quality limits

Voice rendering uses the existing core renderer seam. Segment caches include
text, provider, voice and render settings. Missing or invalid final exports are
rebuilt while valid segments remain reusable.

WAV QA rejects empty, unreadable, silent, too-short or excessively clipped
audio. Only final artifacts with successful status and QA are exported by the
audio route. A script-only run is never presented as completed audio.

Numeric QA, source coverage and simulated-writer tests do not establish factual
accuracy, natural narration, speaker consistency or long-form adaptation
quality. Review the script and listen before publishing. Real Book writing
acceptance and human long-form quality acceptance are not established by this
delivery. Availability of an external model is not a guarantee of a usable
answer.

## Verification

Automated tests use mocks, fixture audio and simulated writers. They require no
API key, paid service, model download or GPU:

```bash
cd apps/api
uv run --no-sync --extra tts ruff check src
uv run --no-sync --extra tts pytest -q
cd ../web
npx svelte-check --threshold error
npm run build
```

`apps/web/scripts/audit_content.cjs` exercises the production UI/API with a
simulated writer and an already configured voice. The manual
`scripts/verify_content_core.py` and `scripts/verify_content_budget.py` harnesses
accept existing model paths. Their results are installation-specific, not
portable performance or listening-quality promises.

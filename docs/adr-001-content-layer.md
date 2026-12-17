# ADR 001: content engine as a layer inside the API

Status: accepted. Date: 2026-12-14.

## Context

The roadmap asks for two content modes, Full Content and Book Adaptation, on
top of the existing Vozonda core. The core already has a job store, a pipeline,
a script contract, TTS renderers, an HTTP API and a web UI. A separate service
or a second job store would duplicate all of it and split the state.

## Decision

1. **One repository, one core.** The content engine lives in
   `apps/api/src/vozonda_api/podcast_content/` and imports the core's script
   contract, settings style and TTS runners. It does not add a second database
   or a second admin app.
2. **One database, content tables inside it.** A content run has its own stages
   (input, analyze, inventory or charter, plan, script, audit, audio, package)
   and keeps them in namespaced `content_*` tables in the same SQLite file as
   the core jobs (`VOZONDA_DB`, default `data/jobs.db`). `jobs.init_db()` is the
   single migration entry point. Content runs are deliberately not rows of
   `jobs`: that table is a URL job whose rows feed `/episodes` and the RSS feed,
   so reusing it would leak book runs into the podcast library. The state that
   matters (runs, stages, artifacts, segments, provider requests) is shared at
   the durability layer, not duplicated into a second store.
3. **HTTP before UI.** The routes live in `routers/content.py` under
   `/content`, following the existing `routers/billing.py` pattern: it is a
   router, because `main.py` is too large to grow. Every mutation needs the
   core write token; reads stay open on loopback.
4. **Source snapshot per run.** `POST /content/runs` copies the source to
   `<run>/source.md`. A resume never depends on the user's file still being
   there or unchanged.
5. **Single speaker by default.** `speaker_mode=single` is the default; more
   speakers need both the script contract and provider support.
6. **Two prompts, two pipelines.** Full Content and Book Adaptation have their
   own prompts, planners and rules. Full Content is never shortened to fit:
   long sources become more episodes.
7. **No blind retries.** An unknown provider outcome is recorded as `UNKNOWN`
   and is not sent again by the cache path.

## Consequences

- The web UI gains one lazy screen (`ContentScreen.svelte`) instead of a second
  admin app.
- The content layer can be tested without the API, the network or an API key.
- There is one SQLite file and one migration pass. The content layer owns only
  its `content_*` tables, and the core job store never sees content runs.

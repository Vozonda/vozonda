<script lang="ts">
  import Icon from './Icon.svelte'
  import {
    contentArtifactUrl,
    contentAudioUrl,
    createContentRun,
    getContentRun,
    listContentProfiles,
    listContentRuns,
    resumeContentRun,
    type ContentAudio,
    type ContentCoverage,
    type ContentProfile,
    type ContentRun,
    type ContentRunSummary
  } from '../api'

  let { onback }: { onback: () => void } = $props()

  // stage order of the workflow; unknown stages go after these
  const STAGE_ORDER = ['input', 'analyze', 'inventory', 'charter', 'plan', 'script', 'audit', 'audio', 'package']
  const ARTIFACTS = [
    'inventory',
    'episode-plans',
    'global-plan',
    'episode-profile',
    'speaker-profiles',
    'book-charter',
    'book-decisions',
    'series-memory',
    'script'
  ]

  let runs = $state<ContentRunSummary[]>([])
  let selected = $state<ContentRun | null>(null)
  let profiles = $state<ContentProfile[]>([])
  let profileError = $state('')
  let profilesLoading = $state(true)
  let mode = $state<'full' | 'book'>('full')
  let profile = $state('')
  let markdown = $state('')
  let sourcePath = $state('')
  let busy = $state(false)
  let loading = $state(true)
  let error = $state('')
  let timer: ReturnType<typeof setInterval> | null = null
  let selectionRequest = 0

  const active = $derived(selected !== null && (selected.status === 'running' || selected.status === 'queued'))

  async function refreshRuns() {
    try {
      runs = await listContentRuns()
    } catch (err) {
      error = err instanceof Error ? err.message : 'could not read runs'
    } finally {
      loading = false
    }
  }

  async function refreshProfiles() {
    profilesLoading = true
    profileError = ''
    try {
      profiles = await listContentProfiles()
    } catch (err) {
      profileError = err instanceof Error ? err.message : 'could not read profiles'
    } finally {
      profilesLoading = false
    }
  }

  async function openRun(id: string) {
    const request = ++selectionRequest
    try {
      const run = await getContentRun(id)
      if (request !== selectionRequest) return
      selected = run
      error = ''
    } catch (err) {
      if (request === selectionRequest) error = err instanceof Error ? err.message : 'could not read the run'
    }
  }

  async function start() {
    if (busy) return
    const text = markdown.trim()
    const path = sourcePath.trim()
    if (!text && !path) {
      error = 'paste markdown or name a file in the input folder'
      return
    }
    busy = true
    error = ''
    try {
      const created = await createContentRun({
        mode,
        ...(profile ? { profile } : {}),
        ...(text ? { markdown: text } : { source_path: path })
      })
      await refreshRuns()
      await openRun(created.run_id)
    } catch (err) {
      error = err instanceof Error ? err.message : 'could not start the run'
    } finally {
      busy = false
    }
  }

  async function resume() {
    if (!selected || busy) return
    busy = true
    error = ''
    const id = selected.id
    try {
      await resumeContentRun(id)
      await openRun(id)
      await refreshRuns()
    } catch (err) {
      error = err instanceof Error ? err.message : 'could not resume the run'
    } finally {
      busy = false
    }
  }

  function stopPoll() {
    if (timer) clearInterval(timer)
    timer = null
  }

  $effect(() => {
    void refreshRuns()
    void refreshProfiles()
    return () => {
      selectionRequest += 1
      stopPoll()
    }
  })

  $effect(() => {
    stopPoll()
    if (!active || !selected) return
    const id = selected.id
    timer = setInterval(() => {
      void openRun(id)
      void refreshRuns()
    }, 3000)
    return stopPoll
  })

  function stageRows(run: ContentRun): { name: string; status: string; detail: string }[] {
    const known = STAGE_ORDER.filter((name) => run.stages[name])
    const rest = Object.keys(run.stages).filter((name) => !STAGE_ORDER.includes(name))
    return [...known, ...rest].map((name) => ({
      name,
      status: run.stages[name]?.status ?? 'pending',
      detail: run.stages[name]?.detail ?? ''
    }))
  }

  function coverageRows(run: ContentRun): ContentCoverage[] {
    return run.manifest.coverage ?? []
  }

  function audioRows(run: ContentRun): ContentAudio[] {
    return run.status === 'done' ? run.manifest.audio ?? [] : []
  }

  function clockLabel(seconds?: number): string {
    if (!seconds || seconds <= 0) return ''
    const total = Math.round(seconds)
    return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`
  }

  function statusLabel(status?: string): string {
    if (!status) return 'unknown'
    return status === 'script_ready' ? 'script ready' : status
  }

  function artifactKeys(run: ContentRun): string[] {
    return ARTIFACTS.filter((key) => {
      if (['book-charter', 'book-decisions', 'series-memory'].includes(key) && run.mode !== 'book') return false
      const stage = key === 'script' || key === 'series-memory' ? 'script'
        : key.startsWith('book-') ? 'charter'
        : ['episode-plans', 'global-plan'].includes(key) ? 'plan'
        : ['episode-profile', 'speaker-profiles'].includes(key) ? 'input' : key
      return run.stages[stage]?.status === 'done'
    })
  }

  function modeKeydown(event: KeyboardEvent) {
    if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) return
    event.preventDefault()
    mode = event.key === 'Home' ? 'full' : event.key === 'End' ? 'book' : mode === 'full' ? 'book' : 'full'
    const group = (event.currentTarget as HTMLButtonElement).parentElement
    group?.querySelectorAll<HTMLButtonElement>('button')[mode === 'full' ? 0 : 1]?.focus()
  }
</script>

<div class="content-layout">
  <section class="card" aria-labelledby="new-run-h">
    <h2 id="new-run-h" class="mono card-h"><Icon name="brain" size={18} /> new content run</h2>

    <div class="mode-row">
      <div class="seg" role="radiogroup" aria-label="Content mode">
        <button type="button" role="radio" aria-checked={mode === 'full'} tabindex={mode === 'full' ? 0 : -1} class:sel={mode === 'full'} onkeydown={modeKeydown} onclick={() => (mode = 'full')}>
          full content
        </button>
        <button type="button" role="radio" aria-checked={mode === 'book'} tabindex={mode === 'book' ? 0 : -1} class:sel={mode === 'book'} onkeydown={modeKeydown} onclick={() => (mode = 'book')}>
          book adaptation
        </button>
      </div>
      <p class="mono hint">
        {mode === 'full'
          ? 'keeps every important point. a long source becomes more episodes, not a shorter summary.'
          : 'selects and merges sections, and records a reason for every cut.'}
      </p>
    </div>

    <label class="field">
      <span class="mono field-label">episode profile</span>
      <select class="mono" bind:value={profile} disabled={profilesLoading}>
        <option value="">profile: mode default</option>
        {#each profiles as item (item.profile_id)}
          <option value={item.profile_id}>
            {item.label.toLowerCase()} · {item.target_minutes} min · {item.speaker_mode}
          </option>
        {/each}
      </select>
    </label>

    {#if profileError}
      <p class="mono err" role="alert">could not load episode profiles: {profileError}</p>
      <button type="button" class="quiet mono" onclick={() => void refreshProfiles()} disabled={profilesLoading}>retry profiles</button>
    {/if}

    <label class="field">
      <span class="mono field-label">markdown source</span>
      <textarea class="mono" dir="auto" rows="9" bind:value={markdown} placeholder="# chapter one&#10;&#10;paste the source here"></textarea>
    </label>

    <label class="field">
      <span class="mono field-label">or a file in the input folder</span>
      <input class="mono" type="text" bind:value={sourcePath} placeholder="input/sample-podcast-source.md" />
    </label>

    <div class="actions">
      <button type="button" class="primary mono" onclick={start} disabled={busy}>
        {busy ? 'starting...' : 'start run'}
      </button>
      <button type="button" class="quiet mono" onclick={onback}>back</button>
    </div>

    {#if error}
      <p class="mono err" role="alert">{error}</p>
    {/if}
  </section>

  <section class="card" aria-labelledby="runs-h">
    <h2 id="runs-h" class="mono card-h"><Icon name="history" size={18} /> runs</h2>
    {#if loading}
      <p class="mono hint">// reading runs...</p>
    {:else if runs.length === 0}
      <p class="mono hint">// no runs yet.</p>
    {:else}
      <ul class="runs">
        {#each runs as run (run.id)}
          <li>
            <button
              type="button"
              class="run-row mono"
              class:sel={selected?.id === run.id}
              onclick={() => void openRun(run.id)}
            >
              <span class="run-id">{run.id}</span>
              <span class="run-meta">{run.mode} · {statusLabel(run.status)}{run.current_stage ? ` · ${run.current_stage}` : ''}</span>
            </button>
          </li>
        {/each}
      </ul>
    {/if}
  </section>

  {#if selected}
    {@const stages = stageRows(selected)}
    {@const coverage = coverageRows(selected)}
    {@const audio = audioRows(selected)}
    <section class="card" aria-labelledby="run-h">
      <div class="run-head">
        <h2 id="run-h" class="mono card-h"><Icon name="sliders" size={18} /> {selected.id}</h2>
        <span class="mono badge">{selected.mode}</span>
        <span class="mono badge status">{statusLabel(selected.status)}</span>
      </div>

      <div class="facts mono">
        <span>{selected.manifest.sections ?? 0} sections</span>
        <span>{selected.manifest.chunks ?? 0} chunks</span>
        <span>{selected.manifest.inventory_items ?? 0} coverage items</span>
        <span>{selected.manifest.episodes?.length ?? 0} episodes</span>
        {#if selected.manifest.profile}
          <span>{selected.manifest.profile.label.toLowerCase()} · {selected.manifest.profile.target_minutes} min</span>
        {/if}
        <span>{selected.manifest.segments ?? 0} script lines</span>
        {#if selected.manifest.elapsed_s}<span>{selected.manifest.elapsed_s}s</span>{/if}
      </div>

      <table class="stages mono">
        <thead>
          <tr><th scope="col">stage</th><th scope="col">status</th><th scope="col">detail</th></tr>
        </thead>
        <tbody>
          {#each stages as stage (stage.name)}
            <tr class:failed={stage.status === 'failed'}>
              <td>{stage.name}</td>
              <td>{stage.status}</td>
              <td class="detail">{stage.detail}</td>
            </tr>
          {/each}
        </tbody>
      </table>

      {#if selected.manifest.error}
        <p class="mono err" role="alert">{selected.manifest.error}</p>
      {/if}

      {#if selected.manifest.simulated_llm}
        <p class="mono hint">writer: simulated. this run is not evidence of real model writing.</p>
      {/if}

      {#if selected.manifest.audio_status === 'skipped'}
        <p class="mono hint">{selected.manifest.audio_reason ?? 'audio was skipped'}</p>
      {/if}

      {#if coverage.length > 0}
        <h3 class="mono sub-h">coverage</h3>
        <ul class="coverage mono">
          {#each coverage as row, index (row.episode_id ?? index)}
            <li>
              <span>{row.episode_id ?? `episode ${index + 1}`}</span>
              <span>{row.total_required ?? 0} required · {row.missed ?? 0} missed</span>
            </li>
          {/each}
        </ul>
      {/if}

      {#if selected.manifest.omissions && selected.manifest.omissions.length > 0}
        <h3 class="mono sub-h">recorded cuts</h3>
        <ul class="cuts mono">
          {#each selected.manifest.omissions as line, index (index)}
            <li>{line}</li>
          {/each}
        </ul>
      {/if}

      {#if audio.length > 0}
        <h3 class="mono sub-h">audio</h3>
        <ul class="audio-list">
          {#each audio as entry (entry.episode_id)}
            <li class="audio-row">
              <div class="audio-meta mono">
                <span>{entry.episode_id}</span>
                <span>
                  {entry.script_lines ?? 0} lines
                  {#if entry.qa?.duration_s}· {clockLabel(entry.qa.duration_s)}{/if}
                  {#if entry.qa?.mean_volume_db != null}· {entry.qa.mean_volume_db.toFixed(1)} dBFS{/if}
                </span>
              </div>
               <audio aria-label={`audio for ${entry.episode_id}`} controls preload="none" src={contentAudioUrl(selected.id, entry.episode_id)}></audio>
            </li>
          {/each}
        </ul>
      {/if}

      <h3 class="mono sub-h">artifacts</h3>
      <div class="links">
        {#if selected.stages.package?.status === 'done'}
          <a class="link mono" href={contentArtifactUrl(selected.id, 'report')} target="_blank" rel="noopener">report</a>
        {/if}
        {#each artifactKeys(selected) as key (key)}
          <a class="link mono" href={contentArtifactUrl(selected.id, key)} target="_blank" rel="noopener">{key}</a>
        {/each}
      </div>

        <div class="actions">
          <button type="button" class="primary mono" onclick={resume} disabled={busy || active}>
            {busy ? 'resuming...' : 'resume run'}
          </button>
        </div>
    </section>
  {/if}
</div>

<style>
  .content-layout {
    max-width: var(--content-max-width);
    margin: 0 auto;
    padding: var(--space-4) var(--space-4) var(--space-6);
    display: grid;
    gap: var(--space-4);
  }

  .card {
    display: grid;
    gap: var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    padding: var(--space-4);
    background: color-mix(in srgb, var(--ink) 2%, var(--paper));
  }

  .card-h {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    margin: 0;
    font-size: 1rem;
    letter-spacing: 0.02em;
  }

  .mode-row {
    display: grid;
    gap: var(--space-2);
  }

  .hint {
    margin: 0;
    color: var(--ink-soft);
    font-size: var(--ui-size);
    line-height: 1.5;
  }

  .seg {
    display: inline-flex;
    gap: 2px;
    align-items: center;
    background: color-mix(in srgb, var(--ink) 4%, var(--paper));
    border: 1px solid color-mix(in srgb, var(--ink) 14%, var(--line));
    border-radius: var(--radius);
    padding: 2px;
    width: fit-content;
  }

  .seg button {
    background: transparent;
    border: 1px solid transparent;
    border-radius: calc(var(--radius) - 1px);
    color: var(--ink-soft);
    font-family: var(--font-mono);
    font-size: var(--ui-size);
    min-height: 44px;
    padding: 3px var(--space-3);
    cursor: pointer;
  }

  .seg button:hover:not(.sel) {
    color: var(--ink);
    background: color-mix(in srgb, var(--ink) 8%, var(--paper));
  }

  .seg button.sel {
    background: color-mix(in srgb, var(--green) 12%, var(--paper));
    color: var(--ink);
    border-color: var(--green);
    font-weight: 600;
  }

  .field {
    display: grid;
    gap: var(--space-1);
  }

  .field-label {
    font-size: var(--ui-size);
    color: var(--ink-soft);
    letter-spacing: 0.04em;
  }

  textarea,
  select,
  input {
    width: 100%;
    box-sizing: border-box;
    font-family: var(--font-mono);
    font-size: var(--ui-size);
    color: var(--ink);
    background: color-mix(in srgb, var(--ink) 3%, var(--paper));
    border: 1px solid color-mix(in srgb, var(--ink) 16%, var(--line));
    border-radius: var(--radius);
    padding: 8px 12px;
    min-height: 44px;
  }

  textarea {
    resize: vertical;
    line-height: 1.55;
  }

  textarea:focus-visible,
  select:focus-visible,
  input:focus-visible {
    outline: 2px solid var(--green);
    outline-offset: 2px;
    border-color: var(--green);
  }

  .actions {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    flex-wrap: wrap;
  }

  .primary,
  .quiet {
    font-family: var(--font-mono);
    font-size: var(--ui-size);
    border-radius: var(--radius);
    padding: 6px 14px;
    cursor: pointer;
    min-height: 44px;
  }

  .primary {
    background: var(--green);
    color: var(--paper);
    border: 1px solid var(--green);
    font-weight: 600;
  }

  .primary:disabled {
    opacity: 0.5;
    cursor: default;
  }

  .quiet {
    background: transparent;
    color: var(--ink-soft);
    border: 1px solid var(--line);
  }

  .quiet:hover {
    color: var(--ink);
    border-color: var(--ink-soft);
  }

  .err {
    color: var(--danger);
    margin: 0;
    overflow-wrap: anywhere;
  }

  .runs {
    list-style: none;
    margin: 0;
    padding: 0;
    display: grid;
    gap: var(--space-1);
  }

  .run-row {
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-3);
    flex-wrap: wrap;
    text-align: left;
    background: transparent;
    border: 1px solid transparent;
    border-radius: var(--radius);
    padding: 6px 8px;
    color: var(--ink);
    cursor: pointer;
  }

  .run-row:hover,
  .run-row.sel {
    border-color: var(--green);
    background: color-mix(in srgb, var(--green) 4%, transparent);
  }

  .run-id {
    overflow-wrap: anywhere;
  }

  .run-meta {
    color: var(--ink-soft);
    font-size: var(--ui-size);
  }

  .run-head {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    flex-wrap: wrap;
  }

  .badge {
    display: inline-block;
    background: color-mix(in srgb, var(--ink) 8%, var(--paper));
    color: var(--ink);
    padding: 1px 6px;
    border-radius: var(--radius);
    font-size: var(--ui-size);
    letter-spacing: 0.06em;
  }

  .badge.status {
    background: color-mix(in srgb, var(--green) 12%, var(--paper));
    color: var(--ink);
    border: 1px solid color-mix(in srgb, var(--green) 30%, transparent);
  }

  .facts {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-3);
    color: var(--ink-soft);
    font-size: var(--ui-size);
  }

  .stages {
    width: 100%;
    border-collapse: collapse;
    font-size: var(--ui-size);
  }

  .stages th,
  .stages td {
    text-align: left;
    padding: 4px 8px;
    border-bottom: 1px solid color-mix(in srgb, var(--line) 60%, transparent);
    vertical-align: top;
  }

  .stages th {
    color: var(--ink-soft);
    font-weight: 500;
  }

  .stages tr.failed td {
    color: var(--danger);
  }

  .stages .detail {
    color: var(--ink-soft);
    overflow-wrap: anywhere;
  }

  .sub-h {
    margin: var(--space-2) 0 0;
    font-size: var(--ui-size);
    color: var(--ink-soft);
    letter-spacing: 0.04em;
  }

  .coverage,
  .cuts {
    list-style: none;
    margin: 0;
    padding: 0;
    display: grid;
    gap: var(--space-1);
    color: var(--ink-soft);
    font-size: var(--ui-size);
  }

  .coverage li {
    display: flex;
    justify-content: space-between;
    gap: var(--space-3);
    flex-wrap: wrap;
  }

  .cuts li {
    overflow-wrap: anywhere;
  }

  .audio-list {
    list-style: none;
    margin: 0;
    padding: 0;
    display: grid;
    gap: var(--space-2);
  }

  .audio-row {
    display: grid;
    gap: var(--space-1);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    padding: var(--space-2);
  }

  .audio-meta {
    display: flex;
    justify-content: space-between;
    gap: var(--space-3);
    flex-wrap: wrap;
    color: var(--ink-soft);
    font-size: var(--ui-size);
  }

  audio {
    width: 100%;
  }

  .links {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-3);
  }

  .link {
    color: var(--green);
    font-size: var(--ui-size);
    text-decoration: none;
    border-bottom: 1px solid color-mix(in srgb, var(--green) 40%, transparent);
  }

  .link:hover {
    border-bottom-color: var(--green);
  }

  @media (max-width: 480px) {
    .content-layout {
      padding: var(--space-2) var(--space-3) var(--space-4);
    }
    .card {
      padding: var(--space-3);
    }
    .seg {
      width: 100%;
      display: grid;
      grid-template-columns: 1fr 1fr;
    }
  }
</style>

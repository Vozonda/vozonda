/* Browser integration against the real /content API. No route mocks or keys.
 * The caller supplies an isolated database/output and an offline test writer.
 * Actual Piper is optional, but REQUIRE_AUDIO=1 makes audio and resume mandatory.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { createHash } = require('node:crypto');
const { chromium } = require('playwright');

const BASE = process.env.CONTENT_AUDIT_BASE || 'http://127.0.0.1:4173';
const OUT = process.env.CONTENT_AUDIT_OUT;
assert(OUT, 'CONTENT_AUDIT_OUT must name an isolated evidence folder');
fs.mkdirSync(OUT, { recursive: true });
const axe = fs.readFileSync(require.resolve('axe-core/axe.min.js'), 'utf8');
const requireAudio = process.env.CONTENT_AUDIT_REQUIRE_AUDIO === '1';
const result = { status: 'running', scope: 'real production UI/API/store, simulated writer, actual Piper when required', checks: [], runs: [], errors: [], requests: [] };
const save = () => fs.writeFileSync(path.join(OUT, 'browser-verification.json'), JSON.stringify(result, null, 2));
const check = (name, value) => { assert(value, name); result.checks.push(name); save(); };
const hash = (bytes) => createHash('sha256').update(bytes).digest('hex');

async function accessibility(page, label) {
  // Theme changes animate native control backgrounds. Audit the settled theme,
  // not a dark background midway through switching to light text (or reverse).
  await page.evaluate(async () => {
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    await Promise.all(document.getAnimations().map(animation => animation.finished.catch(() => {})));
  });
  await page.addScriptTag({ content: axe });
  const findings = await page.evaluate(async () => (await window.axe.run('.content-layout', {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'] },
  })).violations.map(v => ({ id: v.id, impact: v.impact, nodes: v.nodes.map(n => ({ target: n.target, summary: n.failureSummary })) })));
  result.checks.push({ accessibility: label, violations: findings });
  save();
  assert.deepEqual(findings, [], `${label} accessibility violations`);
  check(`${label}: no horizontal overflow`, await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
  await page.screenshot({ path: path.join(OUT, `${label}.png`), fullPage: true });
}

(async () => {
  save();
  const browser = await chromium.launch();
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const page = await context.newPage();
  const cdp = await context.newCDPSession(page);
  await cdp.send('Network.enable');
  const network = [];
  cdp.on('Network.responseReceived', event => network.push({ url: event.response.url, status: event.response.status, timing: event.response.timing }));
  page.on('pageerror', error => result.errors.push(String(error)));
  page.on('response', response => {
    if (response.url().includes('/content/')) result.requests.push({ url: response.url(), status: response.status() });
  });
  page.on('requestfailed', request => result.requests.push({ url: request.url(), failure: request.failure() }));
  try {
    await page.goto(`${BASE}/#content`);
    await page.getByRole('heading', { name: 'new content run' }).waitFor();
    const profilesResponse = await context.request.get(`${BASE}/content/profiles`);
    result.profile_api = { status: profilesResponse.status(), body: (await profilesResponse.text()).slice(0, 250) };
    await page.getByText('// no runs yet.', { exact: true }).waitFor();
    check('one main landmark', await page.locator('main').count() === 1);
    check('one page heading', await page.locator('h1').count() === 1);
    await page.getByRole('radio', { name: 'full content', exact: true }).focus();
    await page.keyboard.press('ArrowRight');
    check('arrow key selects book', await page.getByRole('radio', { name: 'book adaptation' }).getAttribute('aria-checked') === 'true');
    await page.keyboard.press('Home');
    check('Home selects full', await page.getByRole('radio', { name: 'full content', exact: true }).getAttribute('aria-checked') === 'true');
    await page.getByRole('button', { name: 'start run', exact: true }).click();
    await page.getByRole('alert').filter({ hasText: 'paste markdown' }).waitFor();
    check('empty input gives visible error', true);
    await page.getByLabel('episode profile').selectOption('brief');

    for (const mode of ['full', 'book']) {
      await page.getByRole('radio', { name: mode === 'full' ? 'full content' : 'book adaptation', exact: true }).click();
      const text = `# پژوهش ${mode === 'full' ? 'پاسخ‌گویی' : 'کتاب'}\n\n## روش کار\n\nگروه پژوهش زمان پاسخ‌گویی تیم کوچک را ثبت کرد و یافته‌های بررسی را در گزارش نوشت.\n\n## محدودیت\n\nاین بررسی فقط درباره تیم کوچک بود و نتیجه آن به تیم بزرگ تعمیم داده نمی‌شود.\n` + (mode === 'book' ? '\n## Acknowledgements\n\nThanks to the editorial team.\n' : '');
      await page.getByLabel('markdown source', { exact: true }).fill(text);
      const accepted = page.waitForResponse(r => r.url().endsWith('/content/runs') && r.request().method() === 'POST');
      await page.getByRole('button', { name: 'start run', exact: true }).click();
      const response = await accepted;
      assert.equal(response.status(), 202);
      const { run_id: id } = await response.json();
      await page.getByRole('heading', { name: id, exact: true }).waitFor();
      await page.locator('.run-head .status').filter({ hasText: requireAudio ? /^done$/ : /done|script ready/ }).waitFor({ timeout: 180000 });
      const runResponse = await context.request.get(`${BASE}/content/runs/${id}`);
      const run = await runResponse.json();
      check(`${mode}: real persisted run completed`, run.status === (requireAudio ? 'done' : 'script_ready'));
      check(`${mode}: selected profile persisted`, run.settings.profile_id === 'brief' && run.manifest.profile.profile_id === 'brief');
      check(`${mode}: coverage passed`, run.manifest.coverage.length > 0 && run.manifest.coverage.every(r => r.ok));
      check(`${mode}: simulation explicitly labelled`, await page.getByText('writer: simulated.', { exact: false }).isVisible());
      check(`${mode}: completed run can resume`, await page.getByRole('button', { name: 'resume run', exact: true }).isEnabled());
      if (mode === 'full') check('full does not link nonexistent Book artifacts', await page.getByRole('link', { name: 'book-charter', exact: true }).count() === 0);
      for (const link of await page.locator('.links a').all()) {
        const href = await link.getAttribute('href');
        const artifact = await context.request.get(new URL(href, BASE).href);
        check(`${mode}: artifact ${await link.innerText()} responds`, artifact.status() === 200);
      }
      if (requireAudio) {
        const audio = page.locator('audio').first();
        await audio.evaluate(el => { el.preload = 'auto'; el.load(); });
        await page.waitForFunction(() => document.querySelector('audio')?.readyState >= 1);
        check(`${mode}: browser decodes audio`, await audio.evaluate(el => Number.isFinite(el.duration) && el.duration > 1));
        await audio.evaluate(el => el.play());
        await page.waitForFunction(() => document.querySelector('audio')?.currentTime > 0.2);
        await audio.evaluate(el => el.pause());
        check(`${mode}: playback clock advances`, true);
        const entry = run.manifest.audio[0];
        const download = await context.request.get(`${BASE}/content/runs/${id}/audio/${entry.episode_id}`);
        check(`${mode}: downloaded audio matches published file`, hash(await download.body()) === hash(fs.readFileSync(entry.path)));
      }
      const script = await context.request.get(`${BASE}/content/runs/${id}/artifacts/script`);
      const scriptHash = hash(await script.body());
      const resumed = page.waitForResponse(r => r.url().endsWith(`/content/runs/${id}/resume`) && r.request().method() === 'POST');
      await page.getByRole('button', { name: 'resume run', exact: true }).click();
      assert.equal((await resumed).status(), 202);
      await page.getByRole('button', { name: 'resume run', exact: true }).click({ trial: true, timeout: 180000 });
      await page.locator('.run-head .status').filter({ hasText: requireAudio ? /^done$/ : /script ready/ }).waitFor({ timeout: 180000 });
      const after = await (await context.request.get(`${BASE}/content/runs/${id}`)).json();
      check(`${mode}: resume retains profile and clears errors`, after.manifest.profile.profile_id === 'brief' && !after.manifest.error);
      check(`${mode}: resume preserves script bytes`, hash(await (await context.request.get(`${BASE}/content/runs/${id}/artifacts/script`)).body()) === scriptHash);
      if (requireAudio) check(`${mode}: resume audio is cached`, after.manifest.audio_status === 'cached');
      result.runs.push({ id, mode, status: after.status, profile: after.manifest.profile, audio_status: after.manifest.audio_status, script_sha256: scriptHash });
      await accessibility(page, `${mode}-desktop-light`);
    }
    for (const color of ['dark', 'light']) {
      await page.emulateMedia({ colorScheme: color });
      await page.setViewportSize({ width: 375, height: 812 });
      await accessibility(page, `book-mobile-${color}`);
    }
    await page.reload();
    await page.getByRole('heading', { name: 'runs', exact: true }).waitFor();
    await page.locator('.run-row').nth(1).waitFor();
    check('runs survive reload', await page.locator('.run-row').count() === 2);
    // Fault injection is separate from the real-service-worker integration.
    const faultContext = await browser.newContext({ serviceWorkers: 'block' });
    const faultPage = await faultContext.newPage();
    await faultPage.route('**/content/profiles', route => route.abort('failed'));
    await faultPage.goto(`${BASE}/#content`);
    await faultPage.getByRole('alert').filter({ hasText: 'could not load episode profiles' }).waitFor();
    check('profile-load fault is visible rather than an empty picker', true);
    await faultPage.unroute('**/content/profiles');
    await faultPage.getByRole('button', { name: 'retry profiles', exact: true }).click();
    await faultPage.getByLabel('episode profile').selectOption('brief');
    check('profile retry recovers after a network fault', await faultPage.getByRole('button', { name: 'retry profiles', exact: true }).count() === 0);
    await faultContext.close();
    check('no uncaught browser errors', result.errors.length === 0);
    result.status = 'passed';
  } catch (error) {
    result.status = 'failed';
    result.error = String(error.stack || error);
    await page.screenshot({ path: path.join(OUT, 'failure.png'), fullPage: true }).catch(() => {});
    process.exitCode = 1;
  } finally {
    result.network = network;
    save();
    await browser.close();
    console.log(JSON.stringify({ status: result.status, checks: result.checks.length, error: result.error, report: path.join(OUT, 'browser-verification.json') }));
  }
})();

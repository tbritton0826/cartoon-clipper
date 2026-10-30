// Isolated dashboard interaction test; no Facebook credentials or worker.
const { chromium } = require('playwright');
const assert = require('assert');

(async () => {
  const browser = await chromium.launch({executablePath: process.env.CARTOON_TEST_CHROME, headless: true});
  try {
  const page = await browser.newPage({viewport: {width: 1440, height: 900}});
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.goto('http://127.0.0.1:15992/', {waitUntil: 'networkidle'});
  const sourceName = `Test ownership ${Date.now()}`;
  await page.locator('#source-name').fill(sourceName);
  await page.locator('#source-path').fill('Owned');
  await page.locator('#source-reference').fill('Personal recordings');
  await page.locator('#source-authorizer').fill('Owner');
  await page.locator('#source-date').fill('2020-01-01');
  await page.locator('#source-auto').check();
  await page.locator('#source-save').click();
  await page.locator('#sources-list').getByText(sourceName, {exact: true}).waitFor();
  await page.locator('#facebook-mode').selectOption('approved_sources');
  await page.waitForFunction(() => window.fetch('/api/facebook').then(r => r.json()).then(d => d.settings.publishing_mode === 'approved_sources'));
  assert.strictEqual(await page.locator('#facebook-auto').isChecked(), false);
  await page.locator('#facebook-automation').click();
  await page.waitForFunction(() => window.fetch('/api/facebook').then(r => r.json()).then(d => d.settings.automation_paused));
  await page.locator('#facebook-automation').click();
  await page.waitForFunction(() => window.fetch('/api/facebook').then(r => r.json()).then(d => !d.settings.automation_paused));
  await page.setViewportSize({width: 390, height: 844});
  await page.locator('#sources-title').scrollIntoViewIfNeeded();
  assert(await page.locator('#source-save').isVisible());
  assert.strictEqual(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1), true, 'Mobile layout overflows horizontally');
  assert.deepStrictEqual(errors, []);
  process.stdout.write('Dashboard source creation, mode selection, and mobile layout passed; automatic uploading remained off.\n');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });

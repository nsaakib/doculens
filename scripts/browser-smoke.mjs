import assert from 'node:assert/strict'
import { existsSync, mkdirSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { chromium } from 'playwright'

const baseURL = process.env.DOCULENS_URL || 'http://127.0.0.1:8000'
const backendURL = process.env.DOCULENS_API_URL || baseURL
const record = process.argv.includes('--record')
const base = path.resolve('docs/capture')
const fixture = (filename) => path.resolve('samples/generated', filename)
const executable = process.env.BROWSER_BIN || [
  'C:/Program Files/Google/Chrome/Application/chrome.exe',
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
].find(existsSync)
mkdirSync(base, { recursive: true })
const browser = await chromium.launch({ executablePath: executable, headless: true })
const context = await browser.newContext({ viewport: { width: 1280, height: 820 } })
if (process.env.DOCULENS_TOKEN) {
  await context.addInitScript((token) => sessionStorage.setItem('doculens-token', token), process.env.DOCULENS_TOKEN)
}
const page = await context.newPage()
const errors = []
page.on('pageerror', (error) => errors.push(error.message))
const frames = []
let cdp
let last
let running = false
const stamp = () => performance.now() / 1000

function receiveFrame({ data, sessionId }) {
  void cdp.send('Page.screencastFrameAck', { sessionId })
  if (!running) return
  const now = stamp()
  if (last && now - last.time < 0.075) return
  const filename = 'frame-' + String(frames.length).padStart(5, '0') + '.jpg'
  writeFileSync(path.join(base, filename), Buffer.from(data, 'base64'))
  last = { filename, time: now }
  frames.push(last)
}

async function title(text, duration = 2400) {
  if (!record) return
  await page.evaluate((label) => {
    let caption = document.querySelector('[data-walkthrough-caption]')
    if (!caption) {
      caption = document.createElement('aside')
      caption.dataset.walkthroughCaption = ''
      caption.style.cssText = 'position:fixed;left:50%;transform:translateX(-50%);bottom:12px;max-width:calc(100% - 32px);z-index:999;background:#17172ef2;color:white;border:1px solid #a08aff;padding:10px 16px;border-radius:9px;font:600 15px/1.4 system-ui;box-shadow:0 4px 18px #14132c44;pointer-events:none'
      document.body.append(caption)
    }
    caption.textContent = label
  }, text)
  await page.waitForTimeout(duration)
}

async function status(name) {
  await page.waitForFunction(async ({ filename, backend }) => {
    const token = sessionStorage.getItem('doculens-token')
    const headers = token ? { Authorization: 'Bearer ' + token } : {}
    const response = await fetch(backend + '/api/documents?q=' + encodeURIComponent(filename), { headers })
    const document = (await response.json()).items?.[0]
    return document && !['queued', 'processing'].includes(document.status)
  }, { filename: name, backend: backendURL }, { timeout: 90_000 })
}

try {
  const health = await (await fetch(backendURL + '/api/health')).json()
  assert.equal(health.database, 'postgresql')
  assert.equal(health.vector, 'pgvector')
  await page.goto(baseURL)
  await page.getByRole('heading', { name: 'Document overview' }).waitFor()
  if (record) {
    cdp = await context.newCDPSession(page)
    cdp.on('Page.screencastFrame', receiveFrame)
    running = true
    await cdp.send('Page.startScreencast', { format: 'jpeg', quality: 85, maxWidth: 1280, maxHeight: 820 })
  }
  await title('DocuLens · Document intelligence backed by PostgreSQL and pgvector')
  await page.getByLabel('Upload documents', { exact: true }).setInputFiles([
    fixture('invoice_1042.pdf'), fixture('supplier_records.xlsx'), fixture('receipt_1044.png'),
    fixture('office_invoice_1043.pdf'), fixture('damaged.pdf'),
  ])
  await page.locator('.upload-results').getByText('invoice_1042.pdf', { exact: true }).waitFor()
  await title('Batch upload queues PDFs, spreadsheets and scanned images for processing.')
  await Promise.all(['invoice_1042.pdf', 'supplier_records.xlsx', 'receipt_1044.png', 'damaged.pdf'].map(status))
  await page.getByRole('button', { name: 'Dark theme' }).click()
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'dark')
  await title('The overview shows processing results, review items and failed files.')
  await page.getByRole('button', { name: 'Light theme' }).click()
  await page.getByRole('button', { name: 'Compare', exact: true }).click()
  await page.getByLabel('Left documents').locator('option', { hasText: 'invoice_1042.pdf' }).waitFor({ state: 'attached' })
  await page.getByLabel('Left documents').selectOption({ label: 'invoice_1042.pdf' })
  await page.getByLabel('Right documents').selectOption({ label: 'supplier_records.xlsx' })
  await page.getByRole('button', { name: 'Compare documents', exact: true }).click()
  await page.locator('.comparison-item').getByText('140.00', { exact: true }).waitFor()
  await title('PDF–Excel verification identifies the 140.00 versus 110.00 total mismatch.')
  await page.locator('.comparison-item').getByRole('button', { name: /invoice_1042.pdf/ }).click()
  await page.getByRole('button', { name: 'Preview', exact: true }).click()
  await page.locator('img.source-image').waitFor()
  await title('Invoice review links each extracted value to its source page.')
  await page.getByRole('button', { name: 'Correct values' }).click()
  await page.getByLabel('Total', { exact: true }).fill('110.00')
  await page.getByLabel('Correction reason').fill('Confirmed the payable total against the supplier ledger.')
  await page.getByRole('button', { name: 'Save correction' }).click()
  await page.getByRole('button', { name: 'Correct values' }).waitFor()
  await page.getByRole('button', { name: 'Correction history' }).click()
  await page.getByText('Confirmed the payable total against the supplier ledger.').waitFor()
  await title('A saved correction reruns validations and records the prior value in the audit history.')
  await page.getByRole('button', { name: 'Back to workspace' }).click()
  await page.getByLabel('Saved comparisons').locator('option').nth(1).waitFor({ state: 'attached' })
  await page.getByLabel('Saved comparisons').selectOption({ index: 1 })
  await page.locator('.comparison-item .badge.matched').waitFor()
  await title('The saved comparison now shows the corrected invoice as matched.')
  await page.getByRole('navigation', { name: 'Workspace' }).getByRole('button', { name: 'Search', exact: true }).click()
  await page.getByLabel('Query', { exact: true }).fill('logistics')
  await page.getByLabel('Search mode').selectOption('semantic')
  await page.getByRole('button', { name: 'Search', exact: true }).last().click()
  await page.locator('.search-results').getByRole('button', { name: 'supplier_records.xlsx' }).first().waitFor()
  await title('pgvector similarity search finds freight records for a logistics query.')
  await page.getByRole('button', { name: 'Processing', exact: true }).click()
  await page.getByRole('button', { name: /damaged.pdf/ }).waitFor()
  await page.getByRole('button', { name: 'Retry', exact: true }).click()
  await page.getByText('Processing queued').waitFor()
  await status('damaged.pdf')
  await title('Failed documents can be retried, with the error history retained.')
  await page.getByRole('button', { name: 'Overview', exact: true }).click()
  if (record) {
    await title('Measured 1,000-page recovery results are included in the evaluation report.')
    running = false
    await cdp.send('Page.stopScreencast')
    const ffconcat = ['ffconcat version 1.0']
    for (let index = 0; index < frames.length; index++) {
      const frame = frames[index]
      ffconcat.push("file '" + frame.filename + "'", 'duration ' + Math.max(0.075, (frames[index + 1]?.time || stamp()) - frame.time).toFixed(3))
    }
    ffconcat.push("file '" + frames.at(-1).filename + "'")
    writeFileSync(path.join(base, 'walkthrough.ffconcat'), ffconcat.join('\n') + '\n')
    const output = spawnSync(process.env.FFMPEG_BIN || 'ffmpeg', [
      '-loglevel', 'error', '-y', '-safe', '0', '-i', path.join(base, 'walkthrough.ffconcat'),
      '-vf', 'fps=24,format=yuv420p', '-c:v', 'libx264', '-movflags', '+faststart', 'docs/walkthrough.mp4',
    ], { stdio: 'inherit' })
    assert.equal(output.status, 0, String(output.error || 'FFmpeg conversion failed'))
    await page.locator('[data-walkthrough-caption]').evaluate((element) => element.remove())
  }
  await page.waitForFunction(() => Number(document.querySelector('.stat strong')?.textContent) >= 5)
  await page.screenshot({ path: path.join(base, 'overview-light.png') })
  await page.getByRole('button', { name: 'Dark theme' }).click()
  await page.screenshot({ path: path.join(base, 'overview-dark.png') })
  await page.setViewportSize({ width: 390, height: 844 })
  await page.getByRole('button', { name: 'Open navigation' }).click()
  await page.getByRole('navigation', { name: 'Workspace' }).getByRole('button', { name: 'Review Queue' }).click()
  assert.equal(await page.locator('body').evaluate((body) => body.scrollWidth), 390)
  assert.deepEqual(errors, [])
  console.log('PASS: Chrome UI upload, review, preview, correction, comparison, search, retry, themes and mobile navigation.')
} finally {
  await browser.close()
}

import assert from 'node:assert/strict'
import { mkdir, writeFile } from 'node:fs/promises'
import { dirname } from 'node:path'
import { test } from 'node:test'

const modUrl = process.env.CAPTAIN_HOOK_MOD_URL
assert.ok(modUrl, 'CAPTAIN_HOOK_MOD_URL must be set')
const { register } = await import(modUrl)

function loadHook() {
  const registered = []
  register((event, hook) => {
    registered.push({ event, hook })
    return { remove() {} }
  }, {})
  assert.equal(registered.length, 1)
  assert.equal(registered[0].event, 'prompt.submit')
  return registered[0].hook
}

test('writes marker before next(e) with 200-codepoint prefix and forwards e unchanged', async () => {
  const hook = loadHook()
  const order = []
  const writes = []
  const prompt = `${'a'.repeat(199)}🚀tail`
  const event = {
    text: prompt,
    isMeta: true,
    wait: false,
    origin: { kind: 'scheduled-trigger' },
  }
  const expectedResult = { text: prompt, origin: event.origin }
  let seenEvent
  const $ = {
    process: { hookEnv: async () => ({ CLAUDE_PLUGIN_DATA: '/tmp/plugin-data/' }) },
    session: { id: async () => 'sess-1' },
    clock: { now: async () => 1700000000123 },
    fs: {
      write: async (path, content) => {
        order.push('write')
        writes.push({ path, content })
      },
    },
  }
  const next = async arg => {
    order.push('next')
    seenEvent = arg
    return expectedResult
  }

  const result = await hook($, event, next)

  assert.equal(result, expectedResult)
  assert.equal(seenEvent, event)
  assert.deepEqual(order, ['write', 'next'])
  assert.equal(writes.length, 1)
  assert.equal(writes[0].path, '/tmp/plugin-data/prompt-origin/sess-1.json')
  const marker = JSON.parse(writes[0].content)
  assert.deepEqual(marker, {
    kind: 'scheduled-trigger',
    isMeta: true,
    text: `${'a'.repeat(199)}🚀`,
    writtenAtMs: 1700000000123,
  })
  assert.equal('server' in marker, false)
  assert.equal(prompt.startsWith(marker.text), true)
})

test('records server for channel origin and isMeta false when omitted', async () => {
  const hook = loadHook()
  const writes = []
  const event = {
    text: '<channel source="plugin:cc-inbox:channel">ping</channel>',
    wait: false,
    origin: { kind: 'channel', server: 'plugin:cc-inbox:channel' },
  }
  const $ = {
    process: { hookEnv: async () => ({ CLAUDE_PLUGIN_DATA: '/tmp/plugin-data' }) },
    session: { id: async () => 'sess-chan' },
    clock: { now: async () => 1700000000456 },
    fs: { write: async (path, content) => writes.push({ path, content }) },
  }

  await hook($, event, async e => ({ text: e.text, origin: e.origin }))

  assert.equal(writes.length, 1)
  assert.deepEqual(JSON.parse(writes[0].content), {
    kind: 'channel',
    server: 'plugin:cc-inbox:channel',
    isMeta: false,
    text: '<channel source="plugin:cc-inbox:channel">ping</channel>',
    writtenAtMs: 1700000000456,
  })
})

test('overwrites per session, caches hookEnv, and tracks session id changes', async () => {
  const hook = loadHook()
  let hookEnvCalls = 0
  let currentSession = 'sess-a'
  const files = new Map()
  const $ = {
    process: {
      hookEnv: async () => {
        hookEnvCalls += 1
        return { CLAUDE_PLUGIN_DATA: '/tmp/data' }
      },
    },
    session: { id: async () => currentSession },
    clock: { now: async () => 1700000000789 },
    fs: { write: async (path, content) => files.set(path, JSON.parse(content)) },
  }

  await hook(
    $,
    { text: 'first', isMeta: true, wait: false, origin: { kind: 'scheduled-trigger' } },
    async e => ({ text: e.text }),
  )
  await hook(
    $,
    { text: 'second', wait: false, origin: { kind: 'composer' } },
    async e => ({ text: e.text }),
  )
  currentSession = 'sess-b'
  await hook(
    $,
    { text: 'third', wait: false, origin: { kind: 'sdk' } },
    async e => ({ text: e.text }),
  )

  assert.equal(hookEnvCalls, 1)
  assert.equal(files.get('/tmp/data/prompt-origin/sess-a.json').kind, 'composer')
  assert.equal(files.get('/tmp/data/prompt-origin/sess-a.json').text, 'second')
  assert.equal(files.get('/tmp/data/prompt-origin/sess-b.json').kind, 'sdk')
})

test('write and host failures never block or alter next(e)', async () => {
  const cases = [
    {
      name: 'fs.write rejects',
      expectWrite: true,
      make: onWrite => ({
        process: { hookEnv: async () => ({ CLAUDE_PLUGIN_DATA: '/tmp/data' }) },
        session: { id: async () => 'sess-err' },
        clock: { now: async () => 1700000000000 },
        fs: {
          write: async () => {
            onWrite()
            throw new Error('disk full')
          },
        },
      }),
    },
    {
      name: 'hookEnv rejects',
      expectWrite: false,
      make: onWrite => ({
        process: { hookEnv: async () => Promise.reject(new Error('PluginDataDirUnknownError')) },
        session: { id: async () => 'sess-err' },
        clock: { now: async () => 1700000000000 },
        fs: { write: async () => onWrite() },
      }),
    },
    {
      name: 'CLAUDE_PLUGIN_DATA missing',
      expectWrite: false,
      make: onWrite => ({
        process: { hookEnv: async () => ({}) },
        session: { id: async () => 'sess-err' },
        clock: { now: async () => 1700000000000 },
        fs: { write: async () => onWrite() },
      }),
    },
    {
      name: 'session.id rejects',
      expectWrite: false,
      make: onWrite => ({
        process: { hookEnv: async () => ({ CLAUDE_PLUGIN_DATA: '/tmp/data' }) },
        session: { id: async () => Promise.reject(new Error('no session')) },
        clock: { now: async () => 1700000000000 },
        fs: { write: async () => onWrite() },
      }),
    },
  ]

  for (const entry of cases) {
    const hook = loadHook()
    let writeCalls = 0
    const $ = entry.make(() => {
      writeCalls += 1
    })
    const event = { text: 'important prompt', wait: false, origin: { kind: 'composer' } }
    const expected = { text: 'important prompt', origin: event.origin }
    let received
    const result = await hook($, event, async arg => {
      received = arg
      return expected
    })
    assert.equal(result, expected, entry.name)
    assert.equal(received, event, entry.name)
    assert.equal(writeCalls, entry.expectWrite ? 1 : 0, entry.name)
  }
})

if (process.env.CAPTAIN_HOOK_ROUNDTRIP_DIR) {
  test('writes real marker files for Python round-trip verification', async () => {
    const hook = loadHook()
    const dataDir = process.env.CAPTAIN_HOOK_ROUNDTRIP_DIR
    let sessionId = 'rt-scheduled'
    const $ = {
      process: { hookEnv: async () => ({ CLAUDE_PLUGIN_DATA: dataDir }) },
      session: { id: async () => sessionId },
      clock: { now: async () => Date.now() },
      fs: {
        write: async (path, content) => {
          await mkdir(dirname(path), { recursive: true })
          await writeFile(path, content, 'utf8')
        },
      },
    }

    const longPrompt = `${'p'.repeat(199)}🚀 scheduled prompt body`
    await hook(
      $,
      { text: longPrompt, isMeta: true, wait: false, origin: { kind: 'scheduled-trigger' } },
      async e => ({ text: e.text }),
    )

    sessionId = 'rt-channel'
    await hook(
      $,
      {
        text: '<channel source="plugin:cc-inbox:channel">hello</channel>',
        isMeta: true,
        wait: false,
        origin: { kind: 'channel', server: 'plugin:cc-inbox:channel' },
      },
      async e => ({ text: e.text }),
    )
  })
}

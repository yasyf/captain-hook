import assert from 'node:assert/strict'
import { mkdir, readFile, stat, writeFile } from 'node:fs/promises'
import { dirname } from 'node:path'
import { test } from 'node:test'

const modUrl =
  process.env.CAPTAIN_HOOK_MOD_URL ||
  new URL('../captain_hook/hooks/prompt_origin.ts', import.meta.url).href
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

function missingError(op, path) {
  return new Error(`${op} ${path} failed: ENOENT`)
}

function makeFs(initial = {}) {
  const files = new Map(
    Object.entries(initial).map(([path, entry]) => [
      path,
      typeof entry === 'string' ? { content: entry, version: 1 } : { ...entry },
    ]),
  )
  const writes = []
  const fs = {
    stat: async path => {
      const entry = files.get(path)
      if (!entry) {
        throw missingError('stat', path)
      }
      return {
        kind: 'file',
        size: entry.content.length,
        mtimeMs: 1700000000000,
        isLink: false,
        version: entry.version,
      }
    },
    read: async path => {
      const entry = files.get(path)
      if (!entry) {
        throw missingError('read', path)
      }
      return entry.content
    },
    write: async (path, content, options) => {
      writes.push({ path, content, options })
      const entry = files.get(path)
      const current = entry ? entry.version : 0
      if (options?.ifVersion !== undefined && options.ifVersion !== current) {
        return { isSet: false, version: current }
      }
      const nextVersion = current + 1
      files.set(path, { content, version: nextVersion })
      return { isSet: true, version: nextVersion }
    },
  }
  return { files, writes, fs }
}

test('writes marker array before next(e) with 200-codepoint prefix and forwards e unchanged', async () => {
  const hook = loadHook()
  const order = []
  const { writes, fs } = makeFs()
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
      stat: async path => {
        order.push('stat')
        return fs.stat(path)
      },
      read: fs.read,
      write: async (path, content, options) => {
        order.push('write')
        return fs.write(path, content, options)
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
  assert.deepEqual(order, ['stat', 'write', 'next'])
  assert.equal(writes.length, 1)
  assert.equal(writes[0].path, '/tmp/plugin-data/prompt-origin/sess-1.json')
  assert.deepEqual(writes[0].options, { ifVersion: 0 })
  const markers = JSON.parse(writes[0].content)
  assert.deepEqual(markers, [
    {
      kind: 'scheduled-trigger',
      isMeta: true,
      text: `${'a'.repeat(199)}🚀`,
      writtenAtMs: 1700000000123,
    },
  ])
  assert.equal('server' in markers[0], false)
  assert.equal(prompt.startsWith(markers[0].text), true)
})

test('records server for channel origin and isMeta false when omitted', async () => {
  const hook = loadHook()
  const { writes, fs } = makeFs()
  const event = {
    text: '<channel source="plugin:cc-inbox:channel">ping</channel>',
    wait: false,
    origin: { kind: 'channel', server: 'plugin:cc-inbox:channel' },
  }
  const $ = {
    process: { hookEnv: async () => ({ CLAUDE_PLUGIN_DATA: '/tmp/plugin-data' }) },
    session: { id: async () => 'sess-chan' },
    clock: { now: async () => 1700000000456 },
    fs,
  }

  await hook($, event, async e => ({ text: e.text, origin: e.origin }))

  assert.equal(writes.length, 1)
  assert.deepEqual(JSON.parse(writes[0].content), [
    {
      kind: 'channel',
      server: 'plugin:cc-inbox:channel',
      isMeta: false,
      text: '<channel source="plugin:cc-inbox:channel">ping</channel>',
      writtenAtMs: 1700000000456,
    },
  ])
})

test('appends newest last per session, reads hookEnv per prompt, and tracks session id changes', async () => {
  const hook = loadHook()
  let hookEnvCalls = 0
  let currentSession = 'sess-a'
  let now = 1700000000100
  const { files, writes, fs } = makeFs()
  const $ = {
    process: {
      hookEnv: async () => {
        hookEnvCalls += 1
        return { CLAUDE_PLUGIN_DATA: '/tmp/data' }
      },
    },
    session: { id: async () => currentSession },
    clock: { now: async () => now },
    fs,
  }

  await hook(
    $,
    { text: 'check deploy', isMeta: true, wait: false, origin: { kind: 'scheduled-trigger' } },
    async e => ({ text: e.text }),
  )
  now = 1700000000200
  await hook(
    $,
    {
      text: '<channel source="plugin:cc-inbox:channel">note</channel>',
      wait: false,
      origin: { kind: 'channel', server: 'plugin:cc-inbox:channel' },
    },
    async e => ({ text: e.text }),
  )
  now = 1700000000300
  await hook(
    $,
    { text: 'check deploy', wait: false, origin: { kind: 'composer' } },
    async e => ({ text: e.text }),
  )
  currentSession = 'sess-b'
  now = 1700000000400
  await hook(
    $,
    { text: 'third', wait: false, origin: { kind: 'sdk' } },
    async e => ({ text: e.text }),
  )

  assert.equal(hookEnvCalls, 4)
  assert.deepEqual(
    writes.map(w => w.options),
    [{ ifVersion: 0 }, { ifVersion: 1 }, { ifVersion: 2 }, { ifVersion: 0 }],
  )
  const sessA = JSON.parse(files.get('/tmp/data/prompt-origin/sess-a.json').content)
  assert.deepEqual(
    sessA.map(m => [m.kind, m.text, m.writtenAtMs]),
    [
      ['scheduled-trigger', 'check deploy', 1700000000100],
      ['channel', '<channel source="plugin:cc-inbox:channel">note</channel>', 1700000000200],
      ['composer', 'check deploy', 1700000000300],
    ],
  )
  const sessB = JSON.parse(files.get('/tmp/data/prompt-origin/sess-b.json').content)
  assert.deepEqual(sessB.map(m => [m.kind, m.text]), [['sdk', 'third']])
})

test('trims marker history to the last 32 entries, newest last', async () => {
  const hook = loadHook()
  const { files, fs } = makeFs()
  let now = 1700000000000
  const $ = {
    process: { hookEnv: async () => ({ CLAUDE_PLUGIN_DATA: '/tmp/data' }) },
    session: { id: async () => 'sess-trim' },
    clock: { now: async () => now },
    fs,
  }

  for (let i = 0; i < 35; i += 1) {
    now += 1000
    await hook(
      $,
      { text: `prompt-${i}`, wait: false, origin: { kind: i % 2 === 0 ? 'composer' : 'scheduled-trigger' } },
      async e => ({ text: e.text }),
    )
  }

  const stored = JSON.parse(files.get('/tmp/data/prompt-origin/sess-trim.json').content)
  assert.equal(stored.length, 32)
  assert.equal(stored[0].text, 'prompt-3')
  assert.equal(stored[31].text, 'prompt-34')
})

test('retries once on ifVersion conflict and preserves concurrent marker', async () => {
  const hook = loadHook()
  const path = '/tmp/data/prompt-origin/sess-cas.json'
  const initialMarker = {
    kind: 'scheduled-trigger',
    isMeta: true,
    text: 'first',
    writtenAtMs: 1700000000000,
  }
  const concurrentMarker = {
    kind: 'channel',
    server: 'plugin:cc-inbox:channel',
    isMeta: false,
    text: 'concurrent',
    writtenAtMs: 1700000000100,
  }
  const { files, writes, fs } = makeFs({
    [path]: { content: JSON.stringify([initialMarker]), version: 1 },
  })
  let injectedConflict = false
  const $ = {
    process: { hookEnv: async () => ({ CLAUDE_PLUGIN_DATA: '/tmp/data' }) },
    session: { id: async () => 'sess-cas' },
    clock: { now: async () => 1700000000200 },
    fs: {
      stat: fs.stat,
      read: fs.read,
      write: async (target, content, options) => {
        if (!injectedConflict) {
          injectedConflict = true
          files.set(path, {
            content: JSON.stringify([initialMarker, concurrentMarker]),
            version: 2,
          })
        }
        return fs.write(target, content, options)
      },
    },
  }

  await hook(
    $,
    { text: 'ours', wait: false, origin: { kind: 'composer' } },
    async e => ({ text: e.text }),
  )

  assert.equal(writes.length, 2)
  assert.deepEqual(
    writes.map(w => w.options),
    [{ ifVersion: 1 }, { ifVersion: 2 }],
  )
  const stored = JSON.parse(files.get(path).content)
  assert.deepEqual(
    stored.map(m => m.text),
    ['first', 'concurrent', 'ours'],
  )
})

test('stops after one retry when ifVersion keeps conflicting without blocking next(e)', async () => {
  const hook = loadHook()
  let writeAttempts = 0
  const $ = {
    process: { hookEnv: async () => ({ CLAUDE_PLUGIN_DATA: '/tmp/data' }) },
    session: { id: async () => 'sess-busy' },
    clock: { now: async () => 1700000000000 },
    fs: {
      stat: async () => ({ kind: 'file', size: 2, mtimeMs: 1, isLink: false, version: 5 }),
      read: async () => '[]',
      write: async () => {
        writeAttempts += 1
        return { isSet: false, version: 6 }
      },
    },
  }
  const event = { text: 'important', wait: false, origin: { kind: 'composer' } }
  const expected = { text: 'important', origin: event.origin }

  const result = await hook($, event, async () => expected)

  assert.equal(result, expected)
  assert.equal(writeAttempts, 2)
})

test('recovers when existing file holds truncated or non-array JSON', async () => {
  const hook = loadHook()
  const path = '/tmp/data/prompt-origin/sess-corrupt.json'
  const { files, fs } = makeFs({
    [path]: { content: '{"kind":"scheduled-tri', version: 3 },
  })
  const $ = {
    process: { hookEnv: async () => ({ CLAUDE_PLUGIN_DATA: '/tmp/data' }) },
    session: { id: async () => 'sess-corrupt' },
    clock: { now: async () => 1700000000999 },
    fs,
  }

  await hook(
    $,
    { text: 'fresh prompt', wait: false, origin: { kind: 'composer' } },
    async e => ({ text: e.text }),
  )

  assert.deepEqual(JSON.parse(files.get(path).content), [
    {
      kind: 'composer',
      isMeta: false,
      text: 'fresh prompt',
      writtenAtMs: 1700000000999,
    },
  ])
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
          stat: async path => {
            throw missingError('stat', path)
          },
          read: async path => {
            throw missingError('read', path)
          },
          write: async () => {
            onWrite()
            throw new Error('disk full')
          },
        },
      }),
    },
    {
      name: 'fs.stat rejects with non-ENOENT',
      expectWrite: false,
      make: onWrite => ({
        process: { hookEnv: async () => ({ CLAUDE_PLUGIN_DATA: '/tmp/data' }) },
        session: { id: async () => 'sess-err' },
        clock: { now: async () => 1700000000000 },
        fs: {
          stat: async () => {
            throw new Error('permission denied')
          },
          read: async () => '[]',
          write: async () => onWrite(),
        },
      }),
    },
    {
      name: 'fs.read rejects with non-ENOENT',
      expectWrite: false,
      make: onWrite => ({
        process: { hookEnv: async () => ({ CLAUDE_PLUGIN_DATA: '/tmp/data' }) },
        session: { id: async () => 'sess-err' },
        clock: { now: async () => 1700000000000 },
        fs: {
          stat: async () => ({ kind: 'file', size: 2, mtimeMs: 1, isLink: false, version: 1 }),
          read: async () => {
            throw new Error('I/O error')
          },
          write: async () => onWrite(),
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
        fs: { stat: async () => ({}), read: async () => '[]', write: async () => onWrite() },
      }),
    },
    {
      name: 'CLAUDE_PLUGIN_DATA missing',
      expectWrite: false,
      make: onWrite => ({
        process: { hookEnv: async () => ({}) },
        session: { id: async () => 'sess-err' },
        clock: { now: async () => 1700000000000 },
        fs: { stat: async () => ({}), read: async () => '[]', write: async () => onWrite() },
      }),
    },
    {
      name: 'session.id rejects',
      expectWrite: false,
      make: onWrite => ({
        process: { hookEnv: async () => ({ CLAUDE_PLUGIN_DATA: '/tmp/data' }) },
        session: { id: async () => Promise.reject(new Error('no session')) },
        clock: { now: async () => 1700000000000 },
        fs: { stat: async () => ({}), read: async () => '[]', write: async () => onWrite() },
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
    const versions = new Map()
    const $ = {
      process: { hookEnv: async () => ({ CLAUDE_PLUGIN_DATA: dataDir }) },
      session: { id: async () => sessionId },
      clock: { now: async () => Date.now() },
      fs: {
        stat: async path => {
          const info = await stat(path)
          return {
            kind: 'file',
            size: info.size,
            mtimeMs: info.mtimeMs,
            isLink: false,
            version: versions.get(path) ?? 1,
          }
        },
        read: async path => readFile(path, 'utf8'),
        write: async (path, content, options) => {
          const current = versions.get(path) ?? 0
          if (options?.ifVersion !== undefined && options.ifVersion !== current) {
            return { isSet: false, version: current }
          }
          await mkdir(dirname(path), { recursive: true })
          await writeFile(path, content, 'utf8')
          const nextVersion = current + 1
          versions.set(path, nextVersion)
          return { isSet: true, version: nextVersion }
        },
      },
    }

    const longPrompt = `${'p'.repeat(199)}🚀 scheduled prompt body`
    await hook(
      $,
      { text: longPrompt, isMeta: true, wait: false, origin: { kind: 'scheduled-trigger' } },
      async e => ({ text: e.text }),
    )
    await hook(
      $,
      {
        text: '<channel source="plugin:cc-inbox:channel">later ping</channel>',
        isMeta: true,
        wait: false,
        origin: { kind: 'channel', server: 'plugin:cc-inbox:channel' },
      },
      async e => ({ text: e.text }),
    )

    sessionId = 'rt-retyped'
    await hook(
      $,
      { text: 'check deploy status', isMeta: true, wait: false, origin: { kind: 'scheduled-trigger' } },
      async e => ({ text: e.text }),
    )
    await hook(
      $,
      { text: 'check deploy status', isMeta: false, wait: false, origin: { kind: 'composer' } },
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

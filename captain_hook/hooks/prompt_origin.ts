import type { EngineInterface, FsStat, PromptOrigin, PromptSubmitInput, Register } from 'claude-code'

const MARKER_SUBDIR = 'prompt-origin'
const TEXT_PREFIX_CHARS = 200
const MAX_MARKERS = 32
const MAX_WRITE_ATTEMPTS = 2

type PromptOriginMarker = {
  kind: PromptOrigin['kind']
  server?: string
  isMeta: boolean
  text: string
  writtenAtMs: number
}

type MarkerFileState = {
  markers: PromptOriginMarker[]
  version: number
}

function textPrefix(text: string): string {
  return [...text.slice(0, TEXT_PREFIX_CHARS * 2)].slice(0, TEXT_PREFIX_CHARS).join('')
}

function sanitizeSessionId(sessionId: string): string {
  return sessionId.replace(/[^A-Za-z0-9_-]/g, '_')
}

function buildMarker(e: PromptSubmitInput, writtenAtMs: number): PromptOriginMarker {
  const { origin } = e
  const marker: PromptOriginMarker = {
    kind: origin.kind,
    isMeta: Boolean(e.isMeta),
    text: textPrefix(e.text),
    writtenAtMs,
  }
  if (origin.kind === 'channel') {
    marker.server = origin.server
  }
  return marker
}

function isMissingError(err: unknown): boolean {
  if (typeof err === 'object' && err !== null && 'code' in err && err.code === 'ENOENT') {
    return true
  }
  return err instanceof Error && /\bENOENT\b/.test(err.message)
}

function parseStoredMarkers(raw: string): PromptOriginMarker[] {
  try {
    const parsed: unknown = JSON.parse(raw)
    return Array.isArray(parsed) ? (parsed as PromptOriginMarker[]) : []
  } catch {
    return []
  }
}

async function readMarkerState(
  $: EngineInterface,
  path: string,
): Promise<MarkerFileState | undefined> {
  let stat: FsStat
  try {
    stat = await $.fs.stat(path)
  } catch (err) {
    if (isMissingError(err)) {
      return { markers: [], version: 0 }
    }
    throw err
  }
  if (stat.version === undefined) {
    return undefined
  }
  let text: string
  try {
    text = await $.fs.read(path)
  } catch (err) {
    if (isMissingError(err)) {
      return { markers: [], version: 0 }
    }
    throw err
  }
  return { markers: parseStoredMarkers(text), version: stat.version }
}

async function appendMarker(
  $: EngineInterface,
  path: string,
  marker: PromptOriginMarker,
): Promise<void> {
  for (let attempt = 0; attempt < MAX_WRITE_ATTEMPTS; attempt += 1) {
    const state = await readMarkerState($, path)
    if (state === undefined) {
      return
    }
    const nextMarkers = [...state.markers, marker].slice(-MAX_MARKERS)
    const { isSet } = await $.fs.write(path, JSON.stringify(nextMarkers), {
      ifVersion: state.version,
    })
    if (isSet) {
      return
    }
  }
}

export const register: Register = on => {
  let cachedDataDir: string | undefined

  async function resolveDataDir($: EngineInterface): Promise<string | undefined> {
    if (cachedDataDir !== undefined) {
      return cachedDataDir
    }
    const env = await $.process.hookEnv()
    const dataDir = env['CLAUDE_PLUGIN_DATA']
    if (dataDir) {
      cachedDataDir = dataDir
      return dataDir
    }
    return undefined
  }

  on('prompt.submit', async ($, e, next) => {
    try {
      const [dataDir, sessionId, writtenAtMs] = await Promise.all([
        resolveDataDir($),
        $.session.id(),
        $.clock.now(),
      ])
      if (dataDir && sessionId) {
        const root = dataDir.endsWith('/') ? dataDir.slice(0, -1) : dataDir
        const path = `${root}/${MARKER_SUBDIR}/${sanitizeSessionId(sessionId)}.json`
        await appendMarker($, path, buildMarker(e, writtenAtMs))
      }
    } catch {
    }
    return next(e)
  })
}

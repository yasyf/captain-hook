import type { EngineInterface, PromptOrigin, PromptSubmitInput, Register } from 'claude-code'

const MARKER_SUBDIR = 'prompt-origin'
const TEXT_PREFIX_CHARS = 200

type PromptOriginMarker = {
  kind: PromptOrigin['kind']
  server?: string
  isMeta: boolean
  text: string
  writtenAtMs: number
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
        await $.fs.write(path, JSON.stringify(buildMarker(e, writtenAtMs)))
      }
    } catch {
    }
    return next(e)
  })
}

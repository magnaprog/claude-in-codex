import type { EngineInterface, Register } from 'claude-code'

// Claude Code asks every model the same way. A request for a GPT model goes to gpt.py instead of Anthropic, through a
// socket that only this session has. Claude Code reads the answer and runs the tools. Everything else is left alone.
const GPT = /^\{[^{[]*?"model":"gpt-/

let socket: Promise<string> | undefined

function helper($: EngineInterface): Promise<string> {
  return new Promise((resolve, reject) => {
    void (async () => {
      let ready = false
      let text = ''
      let last = 'gpt.py ended'
      try {
        const env = await $.process.hookEnv()
        for await (const piece of $.process.spawn({ argv: ['python3', '-E', $.plugin.root + '/gpt.py', 'serve'], env })) {
          text += piece.text
          const lines = text.split('\n')
          text = lines.pop()!
          for (const line of lines) {
            if (!ready && piece.stream === 'stdout') {
              ready = true
              resolve(line)
            } else if (piece.stream === 'stdout') $.ui.status(line || undefined) // the plan's limit, or its end
            else $.ui.log((last = line), { to: 'debug' })
          }
        }
      } catch (error) {
        text = String(error)
      }
      socket = undefined // the next request starts it again
      reject(new Error(text || last))
    })()
  })
}

export const register: Register = (on) => {
  on('session.start', async ($, e, next) => {
    await $.command.register({ name: 'gpt', description: 'Sign in with ChatGPT to use GPT models here', argumentHint: 'login | login other | logout' })
    return next(e)
  })

  on('command.run', { command: 'gpt' }, async ($, e) => {
    const what = e.args.trim().split(/\s+/)
    if (!/^(login( other)?|logout)$/.test(what.join(' '))) {
      return { text: '/gpt login signs in with ChatGPT, /gpt login other changes the account, /gpt logout signs out. The models are in /model.' }
    }
    const key = crypto.randomUUID().slice(0, 8)
    if (what[0] === 'login') $.ui.status(`waiting for the sign-in at http://127.0.0.1:11455/${key} (Esc stops it)`)
    try {
      const init = { env: { ASK_EITHER_KEY: key }, timeoutMs: 600_000 }
      const { stdout, stderr } = await $.process.run(['python3', '-E', $.plugin.root + '/gpt.py', ...what], init)
      return { text: (stdout + stderr).trim(), isTextDisplayOnly: true } // it names the account, which Anthropic need not know
    } catch (error) {
      return { text: /abort/.test(String(error)) ? 'Stopped.' : String(error) }
    } finally {
      $.ui.status(undefined)
    }
  })

  // The matcher lets every body over 64 KiB through unread, so Claude's own requests come here too.
  on('http.fetch', { init: { body: GPT } }, async ($, e, next) => {
    const body = e.init?.body
    if (next.origin.plugin !== 'engine' || typeof body !== 'string' || !GPT.test(body)) return next(e)
    try {
      socket ??= helper($)
      const { pathname } = new URL(e.url)
      // Of the headers, which hold the Claude login, only the one that marks a /compact goes along.
      const mark = 'x-claude-code-compaction'
      const headers = mark in (e.init?.headers ?? {}) ? { [mark]: '1' } : undefined
      return await next({ ...e, url: 'http://localhost' + pathname, init: { ...e.init, headers, compress: undefined, socketPath: await socket } })
    } catch (error) {
      return { deny: String(error) }
    }
  })
}

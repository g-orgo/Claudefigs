import { atom, read, update } from 'claude-code'
import type { Register } from 'claude-code'

import type { Pending } from '../types'

const pending = atom({ plugin: 'bom-senso-band', key: 'pending' } as const, null)
const now = atom({ plugin: 'bom-senso-band', key: 'now' } as const, 0)

const RULE_LIMIT = 90
const ASK_WAIT_MS = 10_000
const ASK_TICK_MS = 250
const RECOMMENDED = /\((recommended|recomendad[oa])\)/i
const AUTO_CONTEXT =
  'bom-senso-band: the question was on screen and the user did not interact within 10 s, so the recommended option of each question was picked automatically. ' +
  'Say so in one line to the user (pt-BR) and carry on; if they later want another option, follow it.'

type Question = { question: string; multiSelect?: boolean; options: ReadonlyArray<{ label: string }> }

// The answer a dialog would return when every question has a recommended option; null otherwise.
const recommendedAnswers = (questions: readonly Question[]): Record<string, string> | null => {
  const answers: Record<string, string> = {}
  for (const q of questions) {
    const picks = (q.options ?? []).filter(o => RECOMMENDED.test(o.label)).map(o => o.label)
    if (picks.length === 0 || (!q.multiSelect && picks.length > 1)) return null
    answers[q.question] = picks.join(', ')
  }
  return questions.length > 0 ? answers : null
}

const seconds = (deadline: number, t: number) => Math.max(1, Math.ceil((deadline - t) / 1000))

const clip = (text: string) => (text.length > RULE_LIMIT ? `${text.slice(0, RULE_LIMIT - 3)}...` : text)

export const register: Register = on => {
  let home = ''
  let session = ''

  const statePath = () => `${home}/.claude/state/bom-senso/pending.json`
  const storePath = () => `${home}/.claude/local-plugins/plugins/bom-senso/scripts/store.py`

  on('session.start', async ($, e, next) => {
    const env = await $.process.hookEnv()
    session = env.CLAUDE_CODE_SESSION_ID ?? ''
    home = (await $.process.run(['printenv', 'HOME'])).stdout.trim()

    $.clock.every(1000, async () => {
      if (!home || !session) return
      const t = await $.clock.now()
      let item: Pending | null = null
      try {
        if (await $.fs.exists(statePath())) {
          const rows = JSON.parse(await $.fs.read(statePath())) as Record<string, Pending>
          const row = rows[session]
          item = row && row.deadline > t ? row : null
        }
      } catch {
        item = null
      }
      const current = await read($, pending)
      if (item === null && current === null) return
      await update($, pending, () => item)
      await update($, now, () => t)
    })

    return next(e)
  })

  // Opens the question dialog at once and follows the recommended option only after 10 s without interaction.
  on('tool.call', { tool: 'AskUserQuestion' }, async ($, e, next) => {
    const given = e.answers && Object.keys(e.answers).length > 0
    const answers = given ? null : recommendedAnswers(e.questions as readonly Question[])
    if (answers === null) return next(e)

    const id = e.tool_use_id
    let settled = false

    // No key event reaches a mod under the dialog, but the kernel stamps the terminal's access time on
    // every input read. It skips stamps less than 8 s apart, so the time is first moved back.
    const lastInput = async (tty: string) => (await $.process.run(['stat', '-c', '%X', tty])).stdout.trim()
    const armSensor = async () => {
      const name = (await $.process.run(['sh', '-c', 'ps -o tty= -p $PPID'])).stdout.trim()
      if (!/^(pts\/|tty)\d+$/.test(name)) return null
      const tty = `/dev/${name}`
      const { exitCode } = await $.process.run(['touch', '-a', '-d', '16 seconds ago', tty])
      return exitCode === 0 ? { tty, baseline: await lastInput(tty) } : null
    }

    // Resolves true when the whole window passed untouched, false once the user interacts or answers.
    const untouched = async () => {
      const deadline = (await $.clock.now()) + ASK_WAIT_MS
      // Lets the dialog open and the terminal's own replies be read before watching for input.
      await $.clock.sleep(ASK_TICK_MS, { signal: next.signal })
      const sensor = await armSensor().catch(() => null)
      let shown = 0
      while (!settled) {
        if (sensor && (await lastInput(sensor.tty)) !== sensor.baseline) return false
        const t = await $.clock.now()
        if (t >= deadline) return !settled
        const left = seconds(deadline, t)
        if (left !== shown && !settled) {
          shown = left
          $.ui.notice(id, `seguindo o recomendado em ${left}s. Qualquer tecla cancela a contagem.`)
        }
        await $.clock.sleep(ASK_TICK_MS, { signal: next.signal })
      }
      return false
    }

    const dialog = next(e).finally(() => {
      settled = true
    })
    const expired = untouched().catch(() => false)
    const first = await Promise.race([dialog, expired])
    if (first === true) {
      // Returning with the dialog still pending closes it.
      dialog.catch(() => undefined)
      return { result: { questions: e.questions, answers }, context: [AUTO_CONTEXT] }
    }
    if (first === false && !settled) $.ui.notice(id, undefined)
    return dialog
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const item = await read($, pending)
    const t = await read($, now)
    if (e.props.hasSurvey) return next(e)

    const { Box, Button, Text } = $.ui.resolve(e)

    if (item === null || item.deadline <= t) return next(e)

    const decline = async (alsoMute: boolean) => {
      await update($, pending, () => null)
      const argv = ['python3', storePath(), 'decline', session, ...(alsoMute ? ['--mute'] : [])]
      const { exitCode, stdout } = await $.process.run(argv)
      $.ui.toast(exitCode === 0 ? `Bom senso: ${stdout.trim()}` : 'Bom senso: falha ao recusar o exemplo')
    }

    return (
      <Box>
        <Text color="yellow">Bom senso: novo exemplo </Text>
        <Text dimColor>"{clip(item.rule)}" (aceito em {seconds(item.deadline, t)}s) </Text>
        <Button key="decline" label="Nao registrar" onPress={() => decline(false)} />
        <Button key="mute" label="Nao perguntar mais" onPress={() => decline(true)} />
      </Box>
    )
  })
}

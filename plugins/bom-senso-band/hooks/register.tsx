import { atom, read, update } from 'claude-code'
import type { Register } from 'claude-code'

import type { Pending } from '../types'

const pending = atom({ plugin: 'bom-senso-band', key: 'pending' } as const, null)
const asking = atom({ plugin: 'bom-senso-band', key: 'asking' } as const, null)
const now = atom({ plugin: 'bom-senso-band', key: 'now' } as const, 0)

const RULE_LIMIT = 90
const ASK_WAIT_MS = 5000
const ASK_TICK_MS = 250
const RECOMMENDED = /\((recommended|recomendad[oa])\)/i
const WANTS_ALTERNATIVES = /alternativ|op[cç][oõ]es/i
const AUTO_CONTEXT =
  'bom-senso-band: the user did not object within 5 s, so the recommended option of each question was picked automatically. ' +
  'Say so in one line to the user (pt-BR) and carry on; if they later ask for the alternatives, ask again.'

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
  // Ids of AskUserQuestion calls whose auto-answer the user turned down.
  const objected = new Set<string>()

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

  // Follows the recommended option after a short window in which the user can ask for the alternatives.
  on('tool.call', { tool: 'AskUserQuestion' }, async ($, e, next) => {
    const given = e.answers && Object.keys(e.answers).length > 0
    const answers = given ? null : recommendedAnswers(e.questions as readonly Question[])
    if (answers === null) return next(e)

    const id = e.tool_use_id
    let t = await $.clock.now()
    const deadline = t + ASK_WAIT_MS
    objected.delete(id)
    await update($, now, () => t)
    await update($, asking, () => ({ id, summary: Object.values(answers).join('; '), deadline }))
    try {
      while (!objected.has(id) && t < deadline) {
        await $.clock.sleep(ASK_TICK_MS, { signal: next.signal })
        t = await $.clock.now()
        await update($, now, () => t)
      }
    } finally {
      await update($, asking, current => (current?.id === id ? null : current))
    }

    if (objected.delete(id)) return next(e)
    return { result: { questions: e.questions, answers }, context: [AUTO_CONTEXT] }
  })

  // Typing "alternativas" (or "opcoes") during the window opens the question instead of sending a prompt.
  on('prompt.submit', async ($, e, next) => {
    const open = await read($, asking)
    if (open === null || e.command || !WANTS_ALTERNATIVES.test(e.text)) return next(e)
    objected.add(open.id)
    return { drop: 'Bom senso: mostrando as alternativas.' }
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const question = await read($, asking)
    const item = await read($, pending)
    const t = await read($, now)
    if (e.props.hasSurvey) return next(e)

    const { Box, Button, Text } = $.ui.resolve(e)

    if (question !== null && question.deadline > t) {
      const showAlternatives = async () => {
        objected.add(question.id)
        await update($, asking, () => null)
      }

      return (
        <Box>
          <Text color="yellow">Bom senso: seguindo o recomendado em {seconds(question.deadline, t)}s </Text>
          <Text dimColor>"{clip(question.summary)}" </Text>
          <Button key="alternatives" label="Ver alternativas" onPress={showAlternatives} />
          <Text dimColor> ou digite "alternativas"</Text>
        </Box>
      )
    }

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

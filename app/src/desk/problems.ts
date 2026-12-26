// OP24: what the bot says about its own faults, in words for someone who does not program.
import { lookup, text } from './model'
import type { Need } from './model'

/** Faults that stay until a person does something: how the line looks, the title, what to do, and what holds until then. */
const ACT: [RegExp, string, string, string][] = [
  [
    /no space left on device|not enough space on the disk|database or disk is full/i,
    'The disk of the PC is full',
    'Free up space on the PC',
    'The bot cannot save its work until then.'
  ],
  [
    /database disk image is malformed|file is not a database/i,
    "The bot's database is damaged",
    'Ask for a repair',
    'Figures here may be wrong or missing until then.'
  ],
  [
    /^pull failed: .*(authentication failed|could not read (username|password)|permission denied \(publickey|invalid username or (password|token))/i,
    'The bot is signed out of GitHub',
    'Sign in to GitHub on the PC',
    'It gets no updates and no commands until then.'
  ],
  [
    /^pull failed: .*(not possible to fast-forward|diverg|would be overwritten|unmerged|unresolved conflict|not concluded your merge)/i,
    'The bot cannot install its updates',
    'Ask for a repair',
    'It goes on with the old version and gets no commands until then.'
  ],
  [
    /^commands\.json(:| unreadable: (JSONDecodeError|UnicodeDecodeError|ValueError)\b)/,
    'The bot cannot read its list of commands',
    'Ask for a repair',
    'It goes on without new commands until then.'
  ]
]

const NEXT_RUN = 'The bot tries again at its next run.'

/** Faults that pass by themselves or that nobody has to mend now. */
const KNOW: [RegExp, string, string][] = [
  [/^(git )?\S+ timed out after \d/, 'The internet or GitHub was too slow.', NEXT_RUN],
  [/^pull failed: /, 'The bot could not fetch its updates and commands.', NEXT_RUN],
  [/^tick budget exhausted before /, 'The bot ran out of time before it could send its data.', NEXT_RUN],
  [/^commands\.json unreadable: /, 'The bot could not open its list of commands.', NEXT_RUN],
  [/^a command without a usable id was skipped$/, 'The bot could not read a command.', 'It was not carried out.'],
  [/^command .+ refused: /, 'The bot refused a command.', 'It was not carried out.'],
  [/^more than \d+ new commands; /, 'Some commands still wait.', 'The bot takes them up at its next run.']
]

/** A step of the bot that broke off: "<step>: <kind of error>: <text>". */
const STEP: Record<string, [string, string]> = {
  'status copy': ['The bot could not check its data for damage.', 'Some figures here may be missing.'],
  'posts today': ["The bot could not count today's posts.", 'The number of posts today may be wrong here.'],
  'clip counts': ['The bot could not count its clips.', 'The number of clips may be missing here.'],
  'post plan': ['The bot could not read its plan.', 'The next posts may be missing here.'],
  campaigns: ['The bot could not read its campaigns.', 'They may be missing here.'],
  sources: ['The bot could not count the campaigns of each marketplace.', 'The number of live campaigns may be missing here.'],
  'recent posts': ['The bot could not read its newest posts.', 'Posts may be missing here.'],
  earnings: ['The bot could not add up its views and payouts.', 'Views and money may be missing here.'],
  blocks: ['The bot could not check which accounts are stopped.', 'A stopped account may be missing here.'],
  'muted lanes': ['The bot could not check which of its steps are stopped.', 'A stopped step may be missing here.'],
  'app data': ['The bot could not put all data for this app together.', 'Some figures here may be missing.'],
  'loop check': ['The bot could not check whether it still posts.', 'It may run although this screen says that it does not.'],
  watchdog: ['The check that starts a stopped bot again did not work.', NEXT_RUN],
  'watchdog mark': ['The bot could not note down when it was last started.', NEXT_RUN],
  'stuck tasks': ['The check for steps that hang did not work.', NEXT_RUN],
  'auto-unmute': ['The bot could not start its stopped steps again.', NEXT_RUN],
  pull: ['The bot could not fetch its updates and commands.', NEXT_RUN],
  'read commands': ['The bot could not open its list of commands.', NEXT_RUN],
  'write done': ['The bot could not note down that a command is done.', ''],
  'write status': ['The bot could not save its own status.', NEXT_RUN],
  'free space': ['The bot could not check the free space of the PC.', ''],
  events: ['The bot could not read its own log.', ''],
  heads: ['The bot could not check which version it runs.', '']
}

/** Every line that is not about unreadable data (OP23), each exactly once: `act` for "Needs you", `know` for "Bot problems". */
export function problemsOf(errors: unknown): { act: Need[]; know: Need[] } {
  const act: Need[] = []
  const know: Need[] = []
  for (const [i, e] of (Array.isArray(errors) ? errors : []).entries()) {
    const raw = text(e)
    if (!raw || raw.startsWith('unreadable data:')) continue
    const id = `error:${i}`
    const stop = ACT.find(([re]) => re.test(raw))
    if (stop) {
      act.push({ id, title: stop[1], act: stop[2], next: stop[3], raw })
      continue
    }
    const known = KNOW.find(([re]) => re.test(raw))
    const step = lookup(STEP, /^([a-z -]+): \w+: /.exec(raw)?.[1])
    const [title, next] = known ? [known[1], known[2]] : (step ?? ['The bot reported a problem.', ''])
    know.push({ id, title, act: null, next, raw })
  }
  return { act, know }
}

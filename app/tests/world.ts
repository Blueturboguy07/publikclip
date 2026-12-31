// One made-up bot, used by the screen tests.
import type { RawStatus } from '../src/desk/types'

const at = (minutesAgo: number) => new Date(Date.now() - minutesAgo * 60_000).toISOString()
const yt = (n: number) => `https://youtu.be/madeupvid${String(n).padStart(2, '0')}`

export function world(): RawStatus {
  const post = (n: number, account: string, title: string, age: number, o: object = {}) => ({
    id: n, account, platform: 'youtube', title, campaign: 'Made Up Show', url: yt(n), posted_at: at(age), submission: 'submitted',
    views: 1000 * n, views_at: at(30), need: 500, est_usd: n, ...o
  })
  const posts = [
    post(1, 'zz_alpha', 'Oldest clip', 4000),
    post(2, 'zz_alpha', 'Second clip', 3000, { submission: 'rejected', rejection_note: 'Made-up reason: too short' }),
    post(3, 'zz_alpha', 'Third clip', 2000, { views: 100, need: 9000, est_usd: 55 }),
    post(4, 'zz_alpha', 'Newest clip', 100, { views: null, est_usd: 0, thumb_url: 'https://example.com/pic.jpg' }),
    post(5, 'zz_beta', 'Beta clip', 500, { submission: 'rejected' })
  ]
  return {
    time: at(2), loop: { alive: true }, paused: false, blocks: [], muted: [],
    earnings: { paid_usd: 0, est_usd: 98765, views: 12000, posts: 5, tracked: 4, last_tracked: at(60) },
    money: { approved_net_usd: 41.25, pending_net_usd: null },
    posts, recent_posts: posts,
    posts_today: { zz_alpha: 1 },
    post_plan: [
      { account: 'zz_alpha', platform: 'youtube', next_slot_at: at(-90), clip_title: 'Clip waiting to go' },
      { account: 'zz_beta', platform: 'youtube', reason: 'zq odd reason from the bot' },
      { account: 'zz_gamma', platform: 'instagram', action: 'would_post', campaign: 'Made Up Show' }
    ],
    stored_clips: [
      { clip_id: 'k9', title: 'Held clip', account: 'zz_beta', platform: 'youtube', state: 'held', why: 'Made-up hold reason', made_at: at(10) }
    ],
    campaigns: [
      { title: 'Made Up Show', source: 'vyro', status: 'joined', paused: false, closed: false, cpm: { youtube: 2 }, need: { youtube: 500 }, budget_total: 100, budget_spent: 140, ready: 3, posted: 5, url: 'https://example.com/show' },
      { title: 'Paused Thing', source: 'vyro', status: 'paused', cpm: { youtube: 7 } },
      { title: 'Zero Pays', source: 'clipster', status: 'open', cpm: { youtube: 0 } },
      { title: 'Old Thing', source: 'vyro', status: 'ended', cpm: { youtube: 1 } }
    ],
    research: {
      learned: [
        { dimension: 'caption_preset', arm: 'bold', n: 8, views_mean: 4000, value_mean_usd: 777, share: 0.77 },
        { dimension: 'caption_preset', arm: 'plain', n: 6, views_mean: 1000, value_mean_usd: 777, share: 0.77 },
        { dimension: 'caption_preset', arm: 'tiny', n: 2, views_mean: 9000, value_mean_usd: 777, share: 0.77 }
      ],
      references: [
        { url: 'https://youtu.be/refrefref01', title: 'Weak reference', status: 'new', metrics: { perf: 2, views: 100 } },
        { url: 'https://youtu.be/refrefref02', title: 'Strong reference', status: 'new', metrics: { perf: 30, views: 50 } },
        { url: 'https://youtu.be/refrefref03', title: 'Dropped reference', status: 'dismissed', metrics: { perf: 99 } }
      ]
    }
  }
}

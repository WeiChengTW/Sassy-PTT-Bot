// 年度回顧的 LINE 小卡：單張或整組（輪播，LINE 上限 12 張）。以本人名義發送，不吃推播額度。
import type { FlexMessage } from './flexTripCard'
import type { RecapCard, Tone } from './recapCards'

const TONES: Record<Tone, { bg: string; ink: string; muted: string; bar: string; peak: string; rule: string }> = {
  cloth: { bg: '#1E3A2F', ink: '#FFFFFF', muted: '#C9D3CC', bar: '#4C6A5D', peak: '#D6B872', rule: '#3B5A4D' },
  wash: { bg: '#FAF5E9', ink: '#191D1A', muted: '#646B65', bar: '#1E3A2F', peak: '#B8943A', rule: '#E6D09A' },
  sage: { bg: '#C9D3CC', ink: '#191D1A', muted: '#4B524C', bar: '#1E3A2F', peak: '#8F7020', rule: '#A9B7AE' },
  paper: { bg: '#EEF1FA', ink: '#191D1A', muted: '#4B524C', bar: '#1E3A2F', peak: '#B8943A', rule: '#D8DFF3' },
  gold: { bg: '#E6D09A', ink: '#191D1A', muted: '#554213', bar: '#1E3A2F', peak: '#6E5618', rule: '#C6A252' },
}
const MAX_BUBBLES = 12
const BAR_PX = 72

function bubble(card: RecapCard, year: number, scope: string, withButton: boolean) {
  const c = TONES[card.tone]
  const text = (t: string, extra: Record<string, any> = {}) => ({ type: 'text', text: t, color: c.ink, wrap: true, ...extra })
  const long = card.big.length > 12
  const body: any[] = [
    text(card.label, { size: 'sm', color: c.muted }),
    {
      type: 'box', layout: 'baseline', spacing: 'sm', margin: 'sm',
      contents: card.unit
        ? [text(card.big, { size: '4xl', weight: 'bold', flex: 0, wrap: false }), text(card.unit, { size: 'md', flex: 0, wrap: false })]
        : [text(card.big, { size: long ? 'lg' : 'xxl', weight: 'bold' })],
    },
  ]
  if (card.image) {
    body.push({ type: 'image', url: card.image, size: 'md', aspectMode: 'fit', margin: 'lg' })
  }
  if (card.bars) {
    const max = Math.max(...card.bars.values, 1)
    body.push(
      {
        type: 'box', layout: 'horizontal', height: `${BAR_PX}px`, alignItems: 'flex-end', spacing: '2px', margin: 'lg',
        contents: card.bars.values.map((v) => ({
          type: 'box', layout: 'vertical', contents: [], flex: 1,
          height: `${Math.max(2, Math.round((v / max) * BAR_PX))}px`,
          backgroundColor: v === max ? c.peak : c.bar,
        })),
      },
      {
        type: 'box', layout: 'horizontal', margin: 'xs',
        contents: card.bars.ticks.map((t, i) => text(t, { size: 'xxs', color: c.muted, align: i ? 'end' : 'start' })),
      },
    )
  }
  if (card.list?.length) {
    body.push({ type: 'separator', color: c.rule, margin: 'lg' })
    for (const row of card.list) {
      body.push({
        type: 'box', layout: 'horizontal', spacing: 'md', margin: 'md',
        contents: [
          text(row.text, { size: 'sm', flex: 3 }),
          text(row.note, { size: 'sm', flex: 2, align: 'end', color: c.muted }),
        ],
      })
    }
  }
  card.lines.forEach((l, i) => body.push(text(l, { size: 'sm', color: c.muted, margin: i ? 'sm' : 'lg' })))

  const out: any = {
    type: 'bubble', size: 'mega',
    body: { type: 'box', layout: 'vertical', backgroundColor: c.bg, paddingAll: '20px', contents: body },
  }
  if (withButton) {
    const liffId = import.meta.env.VITE_LIFF_ID as string
    out.footer = {
      type: 'box', layout: 'vertical', backgroundColor: c.bg, paddingAll: '16px', paddingTop: '0px',
      contents: [{
        type: 'button', height: 'sm', style: card.tone === 'cloth' ? 'secondary' : 'primary',
        color: card.tone === 'cloth' ? '#E6D09A' : '#1E3A2F',
        action: {
          type: 'uri', label: scope === 'me' ? '看我自己的回顧' : '看完整回顧',
          uri: `https://liff.line.me/${liffId}/recap?year=${year}${scope === 'me' ? '' : '&scope=group'}`,
        },
      }],
    }
  }
  return out
}

/** cards 一張＝單張小卡；多張＝輪播，最後一張（總結）帶按鈕。 */
export function buildRecapFlex(cards: RecapCard[], recap: any): FlexMessage {
  const who = recap.scope === 'me' ? recap.name : (recap.group_name || '群組')
  // 超過上限時保留最後的總結卡
  const picked = cards.length > MAX_BUBBLES ? [...cards.slice(0, MAX_BUBBLES - 1), cards[cards.length - 1]] : cards
  const bubbles = picked.map((c, i) => bubble(c, recap.year, recap.scope, i === picked.length - 1))
  return {
    type: 'flex',
    altText: `${who}的 ${recap.year} 年度回顧`.slice(0, 400),
    contents: bubbles.length === 1 ? bubbles[0] : { type: 'carousel', contents: bubbles },
  } as FlexMessage
}

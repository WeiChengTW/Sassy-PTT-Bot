// 年度回顧的卡片內容：把 API 資料整理成一張張卡，頁面與 LINE 小卡共用同一份，兩邊文字不會不一致。

export type Tone = 'cloth' | 'wash' | 'sage' | 'paper' | 'gold'

export interface RecapCard {
  key: string
  tone: Tone
  label: string                 // 大字上方的一句話
  big: string
  unit?: string
  bigKind: 'num' | 'title' | 'hand'
  lines: string[]
  image?: string
  bars?: { values: number[]; ticks: string[] }
  list?: { text: string; note: string }[]
}

const WEEKDAYS = '日一二三四五六'
const n = (v: number) => v.toLocaleString('en-US')

function dayText(iso: string): string {
  const [y, m, d] = iso.split('-').map(Number)
  return `${m}/${d}（${WEEKDAYS[new Date(y, m - 1, d).getDay()]}）`
}

function shortDate(ts: number, unit: 's' | 'ms'): string {
  const d = new Date(unit === 's' ? ts * 1000 : ts)
  return `${d.getMonth() + 1}/${d.getDate()}`
}

function hourComment(h: number): string {
  if (h < 5) return '別人睡了，你還醒著'
  if (h < 9) return '一天從群組開始'
  if (h < 12) return '上午精神最好'
  if (h < 14) return '午休就是聊天時間'
  if (h < 18) return '下午靠聊天撐過去'
  if (h < 22) return '晚上才是主場'
  return '睡前一定要聊兩句'
}

export function stickerUrl(id: string): string {
  return `https://stickershop.line-scdn.net/stickershop/v1/sticker/${id}/android/sticker.png`
}

export function buildRecapCards(r: any): RecapCard[] {
  const me = r.scope === 'me'
  const until = r.partial_until ? `統計到 ${dayText(r.partial_until)}` : ''
  const cards: RecapCard[] = []
  const add = (c: RecapCard) => cards.push({ ...c, lines: c.lines.filter(Boolean) })

  add({
    key: 'cover', tone: 'cloth', bigKind: 'title',
    label: `${r.year} 年度回顧`, big: me ? r.name : (r.group_name || '我們的群組'),
    lines: [me ? r.group_name || '' : `${r.members} 個人一起寫下的一年`, until],
  })

  const peakMonth = r.months.indexOf(Math.max(...r.months))
  add({
    key: 'total', tone: 'wash', bigKind: 'num',
    label: me ? '這一年，你在群組說了' : '這一年，我們說了', big: n(r.total), unit: '則',
    lines: [
      me ? `發言量第 ${r.rank} 名，佔全群 ${r.share_percent}%` : '',
      `${peakMonth + 1} 月話最多，有 ${n(r.months[peakMonth])} 則`,
    ],
    bars: { values: r.months, ticks: ['1月', '12月'] },
  })

  if (!me && r.top_members?.length) {
    add({
      key: 'top', tone: 'gold', bigKind: 'title',
      label: '今年話最多的人', big: r.top_members[0].name, lines: [],
      list: r.top_members.map((m: any) => ({ text: m.name, note: `${n(m.count)} 則` })),
    })
  }

  add({
    key: 'days', tone: 'sage', bigKind: 'num',
    label: r.streak ? (me ? '你最長連續出現了' : '群組最長連續沒冷場') : (me ? '你出現在群組' : '群組有人說話'),
    big: n(r.streak ? r.streak.days : r.active_days), unit: '天',
    lines: [
      r.streak ? `${dayText(r.streak.start)} 到 ${dayText(r.streak.end)}` : '',
      r.streak ? `全年共有 ${r.active_days} 天${me ? '開口' : '有人說話'}` : '',
      `最熱鬧的是 ${dayText(r.busiest_day.date)}，一天 ${n(r.busiest_day.count)} 則`,
    ],
  })

  add({
    key: 'hours', tone: 'cloth', bigKind: 'num',
    label: me ? '你最常出沒的時間' : '群組最熱鬧的時間', big: String(r.peak_hour), unit: '點',
    lines: [me ? hourComment(r.peak_hour) : ''],
    bars: { values: r.hours, ticks: ['0 點', '23 點'] },
  })

  if (r.keywords.length) {
    add({
      key: 'keywords', tone: 'paper', bigKind: 'title',
      label: me ? '你今年的代表詞' : '今年最常聊到', big: r.keywords[0].word,
      lines: [`「${r.keywords[0].word}」一共出現 ${n(r.keywords[0].count)} 次`],
      list: r.keywords.slice(1).map((k: any) => ({ text: k.word, note: `${n(k.count)} 次` })),
    })
  }

  if (me && r.partner) {
    add({
      key: 'partner', tone: 'wash', bigKind: 'title',
      label: '跟你最聊得來的人', big: r.partner.name,
      lines: [`你們一來一往接了 ${n(r.partner.count)} 次話`, '2 分鐘內接著對方說話算一次'],
    })
  }

  if (r.sticker) {
    add({
      key: 'sticker', tone: 'sage', bigKind: 'num',
      label: me ? '你最愛用的貼圖，用了' : '群組最紅的貼圖，出現', big: n(r.sticker.count), unit: '次',
      lines: [`全年一共傳了 ${n(r.sticker.total)} 張貼圖`],
      image: stickerUrl(r.sticker.sticker_id),
    })
  }

  if (r.quote) {
    const react = [r.quote.laughs ? `${r.quote.laughs} 人笑` : '', r.quote.replies ? `${r.quote.replies} 則回覆` : '']
      .filter(Boolean).join('、')
    add({
      key: 'quote', tone: 'paper', bigKind: 'hand',
      label: me ? '你的年度金句' : '年度金句', big: `「${r.quote.content}」`,
      lines: [`${me ? '' : `${r.quote.user_name}，`}${shortDate(r.quote.timestamp, 'ms')}`, react],
    })
  }

  if (r.trips) {
    add({
      key: 'trips', tone: 'wash', bigKind: 'num',
      label: me ? '你跟大家一起出門' : '我們一起出門', big: String(r.trips.count), unit: '趟',
      lines: r.trips.count > r.trips.items.length ? [`最近的 ${r.trips.items.length} 趟`] : [],
      list: r.trips.items.map((t: any) => ({ text: `${t.emoji} ${t.title}`, note: shortDate(t.start_date, 's') })),
    })
  }

  if (me && r.award) {
    add({
      key: 'award', tone: 'gold', bigKind: 'title',
      label: `${r.year} 年度稱號`, big: r.award.title, lines: [r.award.reason],
    })
  }
  if (!me && r.awards?.length) {
    add({
      key: 'award', tone: 'paper', bigKind: 'title',
      label: '年度頒獎', big: `${r.awards.length} 個獎項`, lines: [],
      list: r.awards.map((a: any) => ({ text: a.title, note: a.name })),
    })
  }

  add({
    key: 'summary', tone: 'cloth', bigKind: 'title',
    label: me ? r.name : r.group_name || '我們的群組', big: `${r.year} 年總結`, lines: [until],
    list: [
      { text: '訊息', note: `${n(r.total)} 則` },
      { text: me ? '出現天數' : '有人說話', note: `${r.active_days} 天` },
      { text: me ? '出沒時間' : '最熱鬧時間', note: `${r.peak_hour} 點` },
      ...(r.keywords.length ? [{ text: '代表詞', note: r.keywords[0].word }] : []),
      ...(me && r.partner ? [{ text: '最佳拍檔', note: r.partner.name }] : []),
      ...(r.trips ? [{ text: '一起出門', note: `${r.trips.count} 趟` }] : []),
      ...(me && r.award ? [{ text: '年度稱號', note: r.award.title }] : []),
    ],
  })
  return cards
}

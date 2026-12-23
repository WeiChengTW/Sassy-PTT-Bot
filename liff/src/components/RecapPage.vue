<template>
  <section class="page" :class="`recap--${card.tone}`" aria-live="polite">
    <div class="page-scroll no-scrollbar">
      <div class="my-auto w-full">
        <!-- 年度稱號：先封著，翻過來才看得到 -->
        <template v-if="sealable">
          <p class="recap-muted text-[15px] rise">{{ card.label }}</p>
          <div class="flip mt-4 rise" :class="{ 'is-open': revealed }">
            <div class="flip-inner">
              <div class="flip-face flip-back sign" :aria-hidden="revealed">
                <span class="flip-frame">
                  <span class="font-num text-4xl font-bold text-accent-200">{{ recap.year }}</span>
                  <span class="text-sm text-[#C9D3CC] mt-2">點一下揭曉</span>
                </span>
              </div>
              <div class="flip-face flip-front" :aria-hidden="!revealed">
                <p class="font-display font-black leading-tight recap-big" :class="card.big.length > 6 ? 'text-[32px]' : 'text-[42px]'">{{ card.big }}</p>
                <p class="text-[15px] leading-relaxed mt-4">{{ card.lines[0] }}</p>
              </div>
            </div>
            <template v-if="revealed">
              <i v-for="f in flakes" :key="f.i" class="flake" :style="f.style" aria-hidden="true" />
            </template>
          </div>
        </template>

        <template v-else>
          <p class="recap-muted text-[15px] rise">{{ card.label }}</p>

          <div class="flex items-end justify-between gap-4 mt-2">
            <!-- 數字：里程表滾動 -->
            <p v-if="card.bigKind === 'num'" class="font-num font-bold text-[84px] leading-none flex items-baseline">
              <span class="sr-only">{{ card.big }}</span>
              <span class="flex" aria-hidden="true">
                <template v-for="(ch, i) in card.big" :key="i">
                  <span v-if="ch >= '0' && ch <= '9'" class="reel">
                    <span class="reel-strip" :style="{ '--to': `-${10 + Number(ch)}em`, animationDelay: `${BASE + i * 70}ms` }">
                      <span v-for="k in 20" :key="k">{{ (k - 1) % 10 }}</span>
                    </span>
                  </span>
                  <span v-else>{{ ch }}</span>
                </template>
              </span>
              <span class="font-sans text-xl font-bold ml-2">{{ card.unit }}</span>
            </p>
            <!-- 金句：一個字一個字寫出來 -->
            <p v-else-if="card.bigKind === 'hand'" class="recap-big font-hand font-bold leading-snug"
               :class="card.big.length > 24 ? 'text-2xl' : 'text-[34px]'">
              <span class="sr-only">{{ card.big }}</span>
              <span aria-hidden="true"><span v-for="(ch, i) in chars" :key="i" class="ink" :style="{ animationDelay: `${BASE + i * writeStep}ms` }">{{ ch }}</span></span>
            </p>
            <!-- 標題：逐字燙印 -->
            <p v-else class="recap-big font-display font-black leading-tight" :class="card.big.length > 8 || card.key === 'summary' ? 'text-[34px]' : 'text-[46px]'">
              <span class="sr-only">{{ card.big }}</span>
              <span aria-hidden="true"><span v-for="(ch, i) in chars" :key="i" class="press" :style="{ animationDelay: `${titleDelay + i * 60}ms` }">{{ ch }}</span></span>
            </p>

            <!-- 出沒時間：指針轉兩圈後停在那個鐘點 -->
            <svg v-if="card.key === 'hours'" class="w-[88px] h-[88px] shrink-0 mb-2" viewBox="0 0 88 88" aria-hidden="true">
              <circle cx="44" cy="44" r="42" fill="none" stroke="var(--rule)" stroke-width="2" />
              <line v-for="k in 12" :key="k" x1="44" y1="6" x2="44" :y2="k % 3 === 1 ? 14 : 10" stroke="var(--muted)" stroke-width="2" :transform="`rotate(${(k - 1) * 30} 44 44)`" />
              <g class="hand" :style="{ '--turn': `${720 + (recap.peak_hour % 12) * 30}deg` }">
                <line x1="44" y1="50" x2="44" y2="18" stroke="var(--peak)" stroke-width="4" stroke-linecap="round" />
              </g>
              <circle cx="44" cy="44" r="4" fill="var(--peak)" />
            </svg>
            <!-- 總結：蓋上年份章 -->
            <span v-if="card.key === 'summary'" class="stamp font-num" aria-hidden="true">{{ recap.year }}</span>
          </div>

          <div v-if="card.key === 'cover'" class="foil-rule w-16 mt-5 draw" aria-hidden="true" />

          <!-- 連續天數：一天蓋一格 -->
          <div v-if="cells" class="flex flex-wrap mt-6" :style="{ gap: cells.size > 12 ? '4px' : '2px' }" aria-hidden="true">
            <i v-for="k in cells.count" :key="k" class="cell" :class="{ 'is-last': k === cells.count }"
               :style="{ width: `${cells.size}px`, height: `${cells.size}px`, animationDelay: `${BASE + (k - 1) * (1100 / cells.count)}ms` }" />
          </div>

          <!-- 拍檔：兩張名條靠攏，話題在中間來回 -->
          <div v-if="card.key === 'partner'" class="flex items-center mt-8" aria-hidden="true">
            <span class="slip slip--l">{{ recap.name }}</span>
            <span class="relative flex-1 min-w-[56px] h-3">
              <span class="thread" /><span class="rally"><i /></span>
            </span>
            <span class="slip slip--r">{{ recap.partner.name }}</span>
          </div>

          <!-- 貼圖：先灑下來，再留一張 -->
          <template v-if="card.image && !badImage">
            <img :src="card.image" alt="貼圖" class="sticker h-40 max-w-full object-contain mt-7" @error="badImage = true" />
            <div class="absolute inset-0 overflow-hidden pointer-events-none" aria-hidden="true">
              <img v-for="k in 9" :key="k" :src="card.image" alt="" class="rain"
                   :style="{ left: `${(k * 37) % 88}%`, width: `${40 + (k * 13) % 30}px`, animationDelay: `${(k * 97) % 620}ms`, '--spin': `${(k % 2 ? 1 : -1) * (40 + k * 9)}deg` }" />
            </div>
          </template>

          <div v-if="card.bars" class="mt-8" aria-hidden="true">
            <div class="flex items-end gap-[3px] h-32">
              <span v-for="(v, i) in card.bars.values" :key="i" class="recap-bar flex-1" :class="{ 'is-peak': v === barMax }"
                    :style="{ height: `${Math.max(1.5, v / barMax * 100)}%`, animationDelay: `${v === barMax ? 1050 : BASE + 100 + i * (500 / card.bars.values.length)}ms` }" />
            </div>
            <div class="recap-muted flex justify-between text-xs mt-1.5 font-num"><span v-for="t in card.bars.ticks" :key="t">{{ t }}</span></div>
          </div>

          <!-- 前三名：第三名先升起，第一名最後 -->
          <ol v-if="card.key === 'top'" class="flex items-end gap-2 mt-8 h-48">
            <li v-for="p in podium" :key="p.rank" class="flex-1 min-w-0 h-full flex flex-col justify-end text-center" :style="{ order: p.order }">
              <span class="rise block" :style="{ animationDelay: `${p.delay + 250}ms` }">
                <span class="block text-sm font-bold truncate">{{ p.name }}</span>
                <span class="recap-muted block text-xs font-num mb-1.5">{{ p.note }}</span>
              </span>
              <span class="podium font-num" :class="{ 'is-first': p.rank === 1 }" :style="{ height: `${p.height}%`, animationDelay: `${p.delay}ms` }">{{ p.rank }}</span>
            </li>
          </ol>

          <ul v-else-if="card.list?.length" class="recap-list mt-7">
            <li v-for="(row, i) in card.list" :key="row.text" class="flex items-baseline justify-between gap-4 py-2.5"
                :class="card.key === 'trips' ? 'drop' : 'rise'"
                :style="{ animationDelay: `${rowDelay(i)}ms`, '--tilt': i % 2 ? '3deg' : '-3deg' }">
              <span class="text-[15px] font-medium min-w-0 break-words">{{ row.text }}</span>
              <span class="recap-muted text-sm font-num text-right shrink-0 max-w-[50%] break-words">{{ row.note }}</span>
            </li>
          </ul>

          <p v-for="(l, i) in card.lines" :key="l" class="text-[15px] leading-relaxed rise" :class="i ? 'mt-1 recap-muted' : 'mt-6'"
             :style="{ animationDelay: `${endDelay + i * 90}ms` }">{{ l }}</p>
        </template>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { RecapCard } from '@/utils/recapCards'

const props = defineProps<{ card: RecapCard; recap: any; revealed: boolean }>()

const BASE = 260   // 等翻頁翻到一半才開演
const badImage = ref(false)

const sealable = props.card.key === 'award' && props.recap.scope === 'me'
// 英文名字不拆字母，避免斷在字中間
const chars = /[A-Za-z]{4,}/.test(props.card.big) ? props.card.big.split(/(?<=\s)/) : Array.from(props.card.big)
const writeStep = Math.min(70, 1400 / chars.length)
const barMax = Math.max(1, ...(props.card.bars?.values || []))
const rows = props.card.list?.length || 0

// 關鍵字從後面的名次往前揭曉，最後才印出第一名
const countdown = props.card.key === 'keywords'
const rowDelay = (i: number) => BASE + 60 + (countdown ? rows - 1 - i : i) * (countdown ? 170 : 80)
const titleDelay = countdown ? BASE + 120 + rows * 170 : props.card.key === 'top' ? 1250 : BASE
const endDelay = computed(() => {
  if (countdown) return titleDelay + 350
  if (props.card.bigKind === 'hand') return BASE + chars.length * writeStep + 150
  if (props.card.key === 'partner' || props.card.key === 'days') return 1350
  if (props.card.bars) return 1200
  return BASE + 350 + rows * 80
})

const cells = (() => {
  if (props.card.key !== 'days' || !props.recap.streak) return null
  const count = props.recap.streak.days
  return { count, size: count > 200 ? 10 : count > 90 ? 12 : count > 40 ? 18 : 26 }
})()

const podium = (() => {
  if (props.card.key !== 'top') return []
  const list = props.recap.top_members
  return list.map((m: any, i: number) => ({
    rank: i + 1, name: m.name, note: props.card.list![i].note,
    order: [2, 1, 3][i], delay: BASE + (list.length - 1 - i) * 280,
    height: Math.max(14, (m.count / list[0].count) * 72),
  }))
})()

const FLAKE_COLORS = ['#B8943A', '#8F7020', '#FAF5E9', '#1E3A2F']
const flakes = Array.from({ length: 26 }, (_, i) => {
  const a = (i / 26) * Math.PI * 2
  const r = 110 + (i * 47) % 90
  return {
    i,
    style: {
      background: FLAKE_COLORS[i % 4], width: `${5 + (i % 3) * 3}px`, height: `${8 + (i % 4) * 2}px`,
      '--x': `${Math.round(Math.cos(a) * r)}px`, '--y': `${Math.round(Math.sin(a) * r)}px`, '--r': `${(i * 83) % 540}deg`,
    },
  }
})
</script>

<style scoped>
.page { position: absolute; inset: 0; background: var(--page); color: var(--ink); backface-visibility: hidden; }
.page-scroll {
  position: absolute; left: 0; right: 0;
  top: calc(76px + env(safe-area-inset-top, 0px)); bottom: calc(74px + env(safe-area-inset-bottom, 0px));
  max-width: 32rem; margin: 0 auto; padding: 1rem 1.75rem;
  overflow-x: hidden; overflow-y: auto; display: flex; flex-direction: column;
}
.recap-muted { color: var(--muted); }
.recap-big { overflow-wrap: anywhere; }
.recap-list > li + li { border-top: 1px solid var(--rule); }

.rise { animation: rise 0.42s cubic-bezier(0.16, 1, 0.3, 1) 180ms backwards; }
@keyframes rise { from { opacity: 0; transform: translateY(14px); } }

.press { display: inline-block; white-space: pre; animation: press 0.38s cubic-bezier(0.2, 0.9, 0.3, 1) backwards; }
@keyframes press { from { opacity: 0; transform: scale(1.7); } 60% { opacity: 1; transform: scale(0.96); } }

.ink { animation: ink 0.18s linear backwards; }
@keyframes ink { from { opacity: 0; } }

.draw { transform-origin: left; animation: draw 0.7s cubic-bezier(0.16, 1, 0.3, 1) 700ms backwards; }
@keyframes draw { from { transform: scaleX(0); } }

.reel { display: inline-block; height: 1em; overflow: hidden; }
.reel-strip { display: block; transform: translateY(var(--to)); animation: reel 1.15s cubic-bezier(0.16, 1, 0.3, 1) backwards; }
.reel-strip > span { display: block; height: 1em; line-height: 1; }
@keyframes reel { from { transform: translateY(0); } }

.hand { transform-origin: 44px 44px; transform: rotate(var(--turn)); animation: hand 1.3s cubic-bezier(0.3, 0.9, 0.3, 1) 260ms backwards; }
@keyframes hand { from { transform: rotate(0deg); } }

.stamp {
  flex-shrink: 0; width: 72px; height: 72px; border: 3px double var(--peak); border-radius: 999px; color: var(--peak);
  display: flex; align-items: center; justify-content: center; font-size: 22px; font-weight: 700;
  transform: rotate(-14deg); animation: stamp 0.34s cubic-bezier(0.3, 0, 0.2, 1) 1150ms backwards;
}
@keyframes stamp { from { opacity: 0; transform: rotate(-4deg) scale(2.4); } 70% { opacity: 1; transform: rotate(-14deg) scale(0.94); } }

.cell { display: block; background: var(--bar); border-radius: 2px; animation: press 0.24s ease-out backwards; }
.cell.is-last { background: var(--peak); }

.slip { max-width: 40%; padding: 0.6rem 0.8rem; background: #fff; border: 1px solid var(--rule); border-radius: 3px; font-weight: 700; font-size: 15px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.slip--l { animation: slip-l 0.6s cubic-bezier(0.16, 1, 0.3, 1) 300ms backwards; }
.slip--r { animation: slip-r 0.6s cubic-bezier(0.16, 1, 0.3, 1) 300ms backwards; }
@keyframes slip-l { from { opacity: 0; transform: translateX(-70px) rotate(-5deg); } }
@keyframes slip-r { from { opacity: 0; transform: translateX(70px) rotate(5deg); } }
.thread { position: absolute; left: 0; right: 0; top: 5px; height: 2px; background: var(--peak); animation: draw 0.35s ease-out 700ms backwards; }
.rally { position: absolute; left: 0; right: 12px; top: 0; animation: rally 0.42s ease-in-out 1000ms 5 alternate both; }
.rally i { display: block; width: 12px; height: 12px; border-radius: 999px; background: var(--ink); }
@keyframes rally { from { transform: translateX(0); } to { transform: translateX(100%); } }

.sticker { animation: sticker 0.75s cubic-bezier(0.3, 0.9, 0.4, 1) 760ms backwards; }
@keyframes sticker {
  from { opacity: 0; transform: translateY(-160px) rotate(-14deg); }
  55% { opacity: 1; transform: translateY(0) rotate(4deg) scale(1.06, 0.92); }
  78% { transform: translateY(-14px) rotate(-2deg); }
}
.rain { position: absolute; top: -90px; opacity: 0; animation: rain 1.25s cubic-bezier(0.4, 0, 0.9, 0.7); }
@keyframes rain { from { opacity: 1; transform: translateY(0); } to { opacity: 1; transform: translateY(calc(100dvh + 100px)) rotate(var(--spin)); } }

.recap-bar { background: var(--bar); transform-origin: bottom; animation: grow 0.55s cubic-bezier(0.2, 1.25, 0.4, 1) backwards; }
.recap-bar.is-peak, .podium.is-first { background: var(--peak); }
@keyframes grow { from { transform: scaleY(0); } }
.podium { display: flex; justify-content: center; padding-top: 0.4rem; font-size: 24px; font-weight: 700; color: #fff; background: var(--bar); transform-origin: bottom; animation: grow 0.6s cubic-bezier(0.16, 1, 0.3, 1) backwards; }

.drop { animation: drop 0.5s cubic-bezier(0.2, 1, 0.3, 1) backwards; }
@keyframes drop { from { opacity: 0; transform: translateY(-36px) rotate(var(--tilt)); } }

.flip { position: relative; height: 260px; perspective: 1000px; }
.flip-inner { position: absolute; inset: 0; transform-style: preserve-3d; transition: transform 0.7s cubic-bezier(0.3, 0.8, 0.3, 1); }
.flip.is-open .flip-inner { transform: rotateY(180deg); }
.flip:not(.is-open) .flip-inner { animation: nudge 2.6s ease-in-out 1.2s 3; }
@keyframes nudge { 0%, 70%, 100% { transform: none; } 78% { transform: rotate(-1.6deg); } 86% { transform: rotate(1.6deg); } 94% { transform: rotate(-0.8deg); } }
.flip-face { position: absolute; inset: 0; border-radius: 4px; backface-visibility: hidden; -webkit-backface-visibility: hidden; }
.flip-back { padding: 10px; }
.flip-frame { height: 100%; border: 1px solid #B8943A; display: flex; flex-direction: column; align-items: center; justify-content: center; }
.flip-front { transform: rotateY(180deg); background: #FAF5E9; border: 1px solid #C6A252; padding: 1.5rem; display: flex; flex-direction: column; justify-content: center; }
.flake { position: absolute; left: 50%; top: 50%; opacity: 0; animation: flake 1.1s cubic-bezier(0.1, 0.8, 0.3, 1) 0.3s; pointer-events: none; }
@keyframes flake { from { opacity: 1; transform: none; } 65% { opacity: 1; } to { opacity: 0; transform: translate(var(--x), var(--y)) rotate(var(--r)); } }

/* 減少動態：直接顯示完成畫面 */
@media (prefers-reduced-motion: reduce) {
  .page *, .page { animation: none !important; transition: none !important; }
}
</style>

<template>
  <div>
    <Teleport to="body">
      <div
        class="recap fixed inset-0 z-[55] overflow-hidden"
        :class="`recap--${card?.tone || 'cloth'}`"
        role="dialog" aria-modal="true" aria-label="年度回顧"
        @touchstart.passive="onTouchStart" @touchend.passive="onTouchEnd"
      >
        <!-- 書頁：往後翻時舊頁掀開，往前翻時舊頁蓋回來 -->
        <div v-if="card" class="book">
          <Transition :name="forward ? 'turn-next' : 'turn-prev'">
            <RecapPage :key="`${recap.scope}-${recap.year}-${card.key}`" :card="card" :recap="recap" :revealed="revealed" />
          </Transition>
        </div>

        <div class="relative z-10 w-full h-full max-w-lg mx-auto flex flex-col">
          <!-- 進度 -->
          <div class="flex gap-1 px-4 pt-[calc(0.75rem+env(safe-area-inset-top,0px))]" aria-hidden="true">
            <span v-for="(c, i) in cards" :key="c.key" class="recap-seg" :class="{ 'is-done': i <= index }" />
          </div>

          <!-- 年份、個人／群組、關閉 -->
          <div class="relative z-10 flex items-center gap-2 px-4 pt-3">
            <select v-if="years.length" :value="recap?.year" aria-label="年份"
                    class="recap-ctl font-num text-sm font-semibold pl-2.5 pr-1" @change="onYear">
              <option v-for="y in years" :key="y" :value="y" class="text-slate-900 bg-white">{{ y }}</option>
            </select>
            <div class="flex" role="group" aria-label="回顧對象">
              <button v-for="s in SCOPES" :key="s.value" type="button" class="recap-ctl recap-ctl--seg px-3 text-xs"
                      :class="{ 'is-on': scope === s.value }" :aria-pressed="scope === s.value" @click="setScope(s.value)">
                {{ s.label }}
              </button>
            </div>
            <button type="button" class="ml-auto -mr-2 w-11 h-11 flex items-center justify-center" aria-label="關閉" @click="close">
              <svg class="w-5 h-5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18" /></svg>
            </button>
          </div>

          <!-- 卡片 -->
          <div class="relative flex-1 min-h-0">
            <p v-if="loading" class="recap-muted absolute inset-0 flex items-center justify-center text-sm" role="status">正在翻這一年的紀錄</p>
            <div v-else-if="!card" class="absolute inset-0 flex flex-col items-center justify-center px-8 text-center">
              <p class="font-display text-2xl font-black">{{ error ? '回顧載入失敗' : '還沒有足夠的紀錄' }}</p>
              <p class="recap-muted text-sm mt-2 leading-relaxed">
                {{ error || (scope === 'me' ? '一年至少要有 30 則訊息才做得出個人回顧，可以先看群組的。' : '群組一年至少要有 30 則訊息。') }}
              </p>
              <button v-if="error" type="button" class="recap-ctl px-4 text-sm mt-4" @click="load()">重試</button>
            </div>
            <template v-else>
              <button type="button" class="absolute inset-y-0 left-0 w-[30%] focus-visible:outline-offset-[-4px]" aria-label="上一張" :disabled="index === 0" @click="tap(-1)" />
              <button type="button" class="absolute inset-y-0 right-0 w-[70%] focus-visible:outline-offset-[-4px]" :aria-label="sealed ? '揭曉年度稱號' : '下一張'" :disabled="isLast" @click="tap(1)" />
            </template>
          </div>

          <!-- 分享 -->
          <div v-if="card" class="px-4 pt-2 pb-[calc(1rem+env(safe-area-inset-bottom,0px))] flex gap-2">
            <button type="button" class="recap-share btn-press" :class="{ 'recap-share--ghost': isLast }" :disabled="sharing" @click="share([card])">分享這張</button>
            <button type="button" class="recap-share btn-press" :class="{ 'recap-share--ghost': !isLast }" :disabled="sharing" @click="share(cards)">分享整組</button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '@/api/client'
import { buildRecapCards, stickerUrl, type RecapCard } from '@/utils/recapCards'
import { buildRecapFlex } from '@/utils/flexRecapCard'
import { shareFlexMessage } from '@/utils/liffShare'
import { useToast } from '@/composables/useToast'
import RecapPage from '@/components/RecapPage.vue'

type Scope = 'me' | 'group'
const SCOPES: { value: Scope; label: string }[] = [{ value: 'me', label: '個人' }, { value: 'group', label: '群組' }]
const SWIPE_PX = 45

const route = useRoute()
const router = useRouter()
const toast = useToast()

const scope = ref<Scope>(route.query.scope === 'group' ? 'group' : 'me')
const years = ref<number[]>([])
const recap = ref<any>(null)
const loading = ref(true)
const error = ref('')
const index = ref(0)
const forward = ref(true)
const sharing = ref(false)
const revealed = ref(false)   // 年度稱號要先揭曉才能翻到下一張

const cards = computed<RecapCard[]>(() => (recap.value ? buildRecapCards(recap.value) : []))
const card = computed<RecapCard | undefined>(() => (loading.value ? undefined : cards.value[index.value]))
const isLast = computed(() => index.value === cards.value.length - 1)
const sealed = computed(() => card.value?.key === 'award' && scope.value === 'me' && !revealed.value)

let ticket = 0   // 快速切換時只採用最後一次的結果
async function load(year?: number) {
  const mine = ++ticket
  loading.value = true
  error.value = ''
  try {
    const res = await api.recap(scope.value, year)
    if (mine !== ticket) return
    years.value = res.years
    recap.value = res.recap
    index.value = 0
    revealed.value = false
    if (res.recap?.sticker) new Image().src = stickerUrl(res.recap.sticker.sticker_id)   // 先載好，輪到那張才不會空等
  } catch (e: any) {
    if (mine !== ticket) return
    recap.value = null
    error.value = e?.message || '請稍後再試'
  }
  loading.value = false
}

function onYear(e: Event) { load(Number((e.target as HTMLSelectElement).value)) }
function setScope(s: Scope) {
  if (scope.value === s) return
  scope.value = s
  load(recap.value?.year)
}
function go(step: number) {
  if (step > 0 && sealed.value) { revealed.value = true; return }
  const next = index.value + step
  if (next < 0 || next >= cards.value.length) return
  forward.value = step > 0
  index.value = next
}

let startX = 0
let startY = 0
let swipedAt = 0
function onTouchStart(e: TouchEvent) { startX = e.touches[0].clientX; startY = e.touches[0].clientY }
function onTouchEnd(e: TouchEvent) {
  const dx = e.changedTouches[0].clientX - startX
  const dy = e.changedTouches[0].clientY - startY
  if (Math.abs(dx) < SWIPE_PX || Math.abs(dx) < Math.abs(dy)) return
  swipedAt = Date.now()
  go(dx < 0 ? 1 : -1)
}
// 滑動後瀏覽器可能再補一個 click，別翻兩頁
function tap(step: number) { if (Date.now() - swipedAt > 400) go(step) }

function close() {
  if (window.history.state?.back) router.back()
  else router.replace('/')
}
function onKey(e: KeyboardEvent) {
  if (e.target instanceof HTMLSelectElement) return
  if (e.key === 'ArrowRight') go(1)
  else if (e.key === 'ArrowLeft') go(-1)
  else if (e.key === 'Escape') close()
}

async function share(list: RecapCard[]) {
  if (sharing.value) return
  sharing.value = true
  try {
    const res = await shareFlexMessage(buildRecapFlex(list, recap.value))
    if (res.success) toast.success('已分享年度回顧')
    else if (res.mode === 'picker') toast.error('已取消分享')
  } catch (e: any) {
    toast.error(e?.message || '分享失敗，請稍後再試')
  } finally {
    sharing.value = false
  }
}

onMounted(() => {
  document.body.style.overflow = 'hidden'
  window.addEventListener('keydown', onKey)
  load(Number(route.query.year) || undefined)
})
onBeforeUnmount(() => {
  document.body.style.overflow = ''
  window.removeEventListener('keydown', onKey)
})
</script>

<style>
/* 色調變數：外框（進度、按鈕）與書頁共用，所以不 scoped */
.recap, .recap--wash { --page: #FAF5E9; --ink: #191D1A; --muted: #4B524C; --bar: #1E3A2F; --peak: #B8943A; --rule: rgba(25, 29, 26, 0.16); }
.recap--cloth { --page: #1E3A2F; --ink: #fff; --muted: #C9D3CC; --bar: #5C7A6D; --peak: #D6B872; --rule: rgba(255, 255, 255, 0.18); }
.recap--sage { --page: #C9D3CC; --ink: #191D1A; --muted: #4B524C; --bar: #1E3A2F; --peak: #8F7020; --rule: rgba(25, 29, 26, 0.16); }
.recap--paper { --page: #EEF1FA; --ink: #191D1A; --muted: #4B524C; --bar: #1E3A2F; --peak: #B8943A; --rule: rgba(25, 29, 26, 0.16); }
.recap--gold { --page: #E6D09A; --ink: #191D1A; --muted: #554213; --bar: #1E3A2F; --peak: #8F7020; --rule: rgba(85, 66, 19, 0.3); }
</style>

<style scoped>
.recap { background: var(--page); color: var(--ink); }
.recap-muted { color: var(--muted); }
.recap-seg { flex: 1; height: 3px; border-radius: 1px; background: var(--rule); transition: background-color 0.2s ease; }
.recap-seg.is-done { background: var(--ink); }
.recap-ctl { height: 36px; border: 1px solid var(--rule); border-radius: 3px; background: transparent; color: var(--ink); }
.recap-ctl--seg:first-child { border-radius: 3px 0 0 3px; border-right: 0; }
.recap-ctl--seg:last-child { border-radius: 0 3px 3px 0; }
.recap-ctl--seg.is-on { background: var(--ink); color: var(--page); }

.recap-share { flex: 1; height: 46px; border-radius: 3px; border: 1px solid #1E3A2F; background: #1E3A2F; color: #fff; font-size: 15px; font-weight: 700; }
.recap-share--ghost { background: transparent; color: #1E3A2F; }
.recap--cloth .recap-share { border-color: #E6D09A; background: #E6D09A; color: #191D1A; }
.recap--cloth .recap-share--ghost { background: transparent; color: #E6D09A; }
.recap-share:disabled { opacity: 0.55; }
.recap :focus-visible { outline-color: var(--ink); }

.book { position: absolute; inset: 0; perspective: 1600px; }
.turn-next-leave-active, .turn-prev-enter-active { z-index: 2; transform-origin: left center; transition: transform 0.55s cubic-bezier(0.45, 0.05, 0.3, 1); }
.turn-next-enter-active, .turn-prev-leave-active { z-index: 1; transition: transform 0.55s linear; }
.turn-next-leave-to, .turn-prev-enter-from { transform: rotateY(-100deg); }
@media (prefers-reduced-motion: reduce) {
  .turn-next-leave-active, .turn-prev-enter-active, .turn-next-enter-active, .turn-prev-leave-active { transition: none; }
}
</style>

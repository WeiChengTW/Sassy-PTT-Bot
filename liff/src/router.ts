import { createRouter, createWebHistory } from 'vue-router'
import { useAuthStore } from '@/stores/auth'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', component: () => import('@/views/DashboardView.vue'), meta: { requiresParticipant: true } },
    { path: '/trips', component: () => import('@/views/TripListView.vue'), meta: { requiresParticipant: true } },
    { path: '/timeline', component: () => import('@/views/TimelineView.vue'), meta: { requiresParticipant: true } },
    { path: '/trips/:id', component: () => import('@/views/TripDetailView.vue'), meta: { requiresParticipant: true } },
    { path: '/badges', component: () => import('@/views/BadgesView.vue'), meta: { requiresParticipant: true } },
    { path: '/admin', component: () => import('@/views/TripAdminListView.vue'), meta: { requiresAdmin: true } },
    { path: '/admin/trips/new', component: () => import('@/views/TripCreateView.vue'), meta: { requiresAdmin: true } },
    { path: '/admin/trips/:id', component: () => import('@/views/TripManageView.vue'), meta: { requiresAdmin: true } },
    { path: '/leaderboard', component: () => import('@/views/LeaderboardView.vue'), meta: { requiresParticipant: true } },
    { path: '/interactions', component: () => import('@/views/InteractionView.vue'), meta: { requiresParticipant: true } },
    { path: '/topics', component: () => import('@/views/TopicsView.vue'), meta: { requiresParticipant: true } },
    { path: '/map', component: () => import('@/views/MapView.vue'), meta: { requiresParticipant: true } },
    { path: '/profile', component: () => import('@/views/ProfileView.vue'), meta: { requiresParticipant: true } },
    { path: '/profile/:userId', component: () => import('@/views/ProfileView.vue'), meta: { requiresParticipant: true } },
    { path: '/pulse', component: () => import('@/views/GroupPulseView.vue'), meta: { requiresParticipant: true } },
    { path: '/compare', component: () => import('@/views/CompareView.vue'), meta: { requiresParticipant: true } },
    { path: '/recap', component: () => import('@/views/RecapView.vue'), meta: { requiresParticipant: true } },
    { path: '/nicknames', component: () => import('@/views/NicknamesView.vue'), meta: { requiresParticipant: true } },
    { path: '/403', component: () => import('@/views/ForbiddenView.vue') },
  ],
})

// 初始化失敗後停在 /403，不再自動重試（否則會無限重導）；使用者按「重試」會重新載入整頁
let initFailed = false

router.beforeEach(async (to) => {
  const auth = useAuthStore()
  if (!auth.initialized) {
    if (initFailed && to.path === '/403') return true
    try {
      await auth.init()
    } catch (e) {
      initFailed = true
      auth.notMember = e instanceof Error && e.message.startsWith('403')
      return to.path === '/403' ? true : { path: '/403', query: { from: to.fullPath } }
    }
    if (!auth.initialized) return false   // 正在前往 LINE 登入
  }
  // 重試成功：回到原本要去的頁面
  if (to.path === '/403' && auth.isMember) {
    const from = to.query.from
    return typeof from === 'string' && from.startsWith('/') && !from.startsWith('/403') ? from : '/'
  }
  if (to.meta.requiresAdmin && auth.role !== 'admin') return '/'
  if (to.meta.requiresParticipant && !auth.isMember) return '/403'
})

export default router

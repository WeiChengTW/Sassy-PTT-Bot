<template>
  <div class="py-20 text-center">
    <EmptyState
      v-if="auth.notMember"
      title="您尚未加入此群組"
      description="本統計數據專為群組成員提供，請先透過 LINE 加入群組後再開啟此頁面！"
    />
    <template v-else>
      <EmptyState title="連線失敗" description="暫時連不上伺服器，請稍後再試一次。" />
      <button type="button" class="btn-press mt-4 px-6 py-3 rounded bg-cloth text-white font-bold" @click="retry">重試</button>
    </template>
  </div>
</template>

<script setup lang="ts">
import EmptyState from '@/components/EmptyState.vue'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const retry = () => location.reload()
</script>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Eye, EyeOff } from 'lucide-vue-next'
import Modal from '../Modal.vue'
import { updateAccount } from '../../lib/api'
import { getAuthToken } from '../../lib/api/core'
import { useI18n } from '../../composables/useI18n'
import { useToast } from '../../composables/useToast'
import type { AccountUiItem } from '../../lib/types'
import { getLocalizedErrorMessage } from '../../lib/types'

type RouteOverrideMode = 'auto' | 'direct' | 'proxy'

const { t } = useI18n()
const toast = useToast()

const props = defineProps<{
  isOpen: boolean
  account: AccountUiItem
}>()

const emit = defineEmits<{ (e: 'close'): void, (e: 'success'): void, (e: 'relogin', name: string): void }>()

const form = ref({
  new_account_name: '',
  remark: '',
  route_override_mode: 'auto' as RouteOverrideMode,
  custom_proxy: '',
})
const initialRouteMode = ref<RouteOverrideMode>('auto')
const showProxySecret = ref(false)
const loading = ref(false)
const error = ref('')

const customProxyConfigured = computed(() => Boolean(props.account?.raw?.custom_proxy_configured))
const customProxyPreview = computed(() => props.account?.raw?.custom_proxy_preview || '')

watch(() => props.isOpen, (val) => {
  if (val && props.account) {
    const rawMode = props.account.raw?.custom_route_mode
    const mode: RouteOverrideMode = rawMode === 'direct' || rawMode === 'proxy' ? rawMode : 'auto'
    initialRouteMode.value = mode
    form.value = {
      new_account_name: props.account.name || '',
      remark: props.account.remark || '',
      route_override_mode: mode,
      custom_proxy: '',
    }
    showProxySecret.value = false
    error.value = ''
  }
}, { immediate: true })

const handleSave = async () => {
  const token = getAuthToken()
  if (!token || !props.account || loading.value) return

  const routeChanged = form.value.route_override_mode !== initialRouteMode.value
    || form.value.custom_proxy.trim().length > 0
  if (
    form.value.route_override_mode === 'proxy'
    && !form.value.custom_proxy.trim()
    && !customProxyConfigured.value
  ) {
    error.value = t('editAccount.proxyRequired')
    return
  }

  loading.value = true
  error.value = ''
  try {
    const payload: {
      new_account_name?: string | null
      remark?: string | null
      route_override_mode?: RouteOverrideMode
      custom_proxy?: string | null
    } = {
      new_account_name: form.value.new_account_name || null,
      remark: form.value.remark || null,
    }
    if (routeChanged) {
      payload.route_override_mode = form.value.route_override_mode
      if (form.value.route_override_mode === 'proxy' && form.value.custom_proxy.trim()) {
        payload.custom_proxy = form.value.custom_proxy.trim()
      }
    }
    await updateAccount(token, props.account.name, payload)
    toast.success(t('editAccount.saveSuccess'))
    emit('success')
    emit('close')
  } catch (e: unknown) {
    error.value = getLocalizedErrorMessage(e, t, t('editAccount.saveFailed'))
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <Modal :isOpen="isOpen" @close="$emit('close')" :title="t('editAccount.title')">
    <div class="space-y-4">
      <div v-if="error" class="ui-alert-error" role="alert">
        {{ error }}
      </div>

      <div class="space-y-1.5">
        <label class="ui-label" for="edit-account-name">{{ t('editAccount.nameLabel') }}</label>
        <input 
          id="edit-account-name"
          v-model="form.new_account_name"
          type="text" 
          :placeholder="t('editAccount.namePlaceholder')"
          class="ui-input"
        >
      </div>

      <div class="space-y-1.5">
        <label class="ui-label" for="edit-account-remark">{{ t('editAccount.remarkLabel') }}</label>
        <input 
          id="edit-account-remark"
          v-model="form.remark"
          type="text" 
          :placeholder="t('editAccount.remarkPlaceholder')"
          class="ui-input"
        >
      </div>

      <div class="space-y-2.5 pt-2 border-t border-[var(--tg-border)]">
        <span class="ui-label block">{{ t('editAccount.routeLabel') }}</span>
        <div class="grid grid-cols-3 gap-2" role="radiogroup" :aria-label="t('editAccount.routeLabel')">
          <button
            v-for="mode in (['auto', 'direct', 'proxy'] as const)"
            :key="mode"
            type="button"
            role="radio"
            :aria-checked="form.route_override_mode === mode"
            :data-route-mode="mode"
            class="rounded-xl border px-3 py-2 text-xs font-semibold transition-colors"
            :class="form.route_override_mode === mode
              ? 'border-[var(--tg-accent)] bg-[var(--tg-accent-soft)] text-[var(--tg-accent-text)]'
              : 'border-[var(--tg-border)] bg-[var(--tg-bg-elevated)] text-[var(--tg-text-muted)] hover:text-[var(--tg-text)]'"
            @click="form.route_override_mode = mode; error = ''"
          >
            {{ t(`editAccount.routeModes.${mode}`) }}
          </button>
        </div>

        <div v-if="form.route_override_mode === 'proxy'" class="space-y-1.5 pt-1">
          <label class="ui-label" for="edit-account-proxy">{{ t('editAccount.proxyLabel') }}</label>
          <p v-if="customProxyConfigured && customProxyPreview" class="text-xs font-mono text-[var(--tg-accent-text)]">
            {{ t('editAccount.proxyCurrent', { preview: customProxyPreview }) }}
          </p>
          <div class="relative">
            <input
              id="edit-account-proxy"
              v-model="form.custom_proxy"
              :type="showProxySecret ? 'text' : 'password'"
              :placeholder="customProxyConfigured ? t('editAccount.proxyReplacePlaceholder') : t('editAccount.proxyPlaceholder')"
              autocomplete="off"
              spellcheck="false"
              class="ui-input !pr-11 font-mono text-xs"
            >
            <button
              type="button"
              class="absolute right-0 top-0 h-full w-10 flex items-center justify-center text-[var(--tg-text-muted)] hover:text-[var(--tg-text)]"
              :aria-label="showProxySecret ? t('settings.hideSecret') : t('settings.showSecret')"
              :aria-pressed="showProxySecret"
              @click="showProxySecret = !showProxySecret"
            >
              <EyeOff v-if="showProxySecret" class="w-4 h-4" />
              <Eye v-else class="w-4 h-4" />
            </button>
          </div>
          <p class="text-[11px] leading-4 text-[var(--tg-text-muted)]">{{ t('editAccount.proxyHint') }}</p>
        </div>
      </div>

    </div>

    <template #footer>
      <div class="flex-1">
        <button 
          type="button"
          class="ui-btn-danger !px-4 !py-2"
          @click="$emit('relogin', account?.name)"
        >
          {{ t('editAccount.relogin') }}
        </button>
      </div>
      <button 
        type="button"
        class="ui-btn-secondary !border-transparent !bg-transparent !px-4 !py-2"
        @click="$emit('close')"
      >
        {{ t('common.cancel') }}
      </button>
      <button 
        type="button"
        class="ui-btn-primary !px-4 !py-2"
        :disabled="loading"
        @click="handleSave"
      >
        {{ loading ? t('common.saving') : t('editAccount.saveChanges') }}
      </button>
    </template>
  </Modal>
</template>

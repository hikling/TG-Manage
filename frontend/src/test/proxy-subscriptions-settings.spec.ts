import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { afterEach, describe, expect, it } from 'vitest'
import i18n from '../i18n'
import ProxySubscriptionsSettings, { type SubscriptionDraft } from '../components/settings/ProxySubscriptionsSettings.vue'
import type { ProxySubscriptionSettings } from '../lib/api/settings'

const status: ProxySubscriptionSettings = {
  primary: { configured: true, status: 'healthy', last_refreshed_at: '2026-10-15T00:00:00Z', imported_count: 4, usable_count: 3, unsupported_count: 2, label: 'Primary provider' },
  fallback: { configured: false, status: 'unconfigured', last_refreshed_at: null, imported_count: 0, usable_count: 0, unsupported_count: 0, label: null },
  manual: { configured: false, status: 'unconfigured', last_refreshed_at: null, imported_count: 0, usable_count: 0, unsupported_count: 0, label: '手动代理' },
  direct_mode: false,
  manual_allow_shared: true,
  latency_threshold_ms: 800,
  route_mode: 'primary',
}
const draft: SubscriptionDraft = {
  primaryUrl: '',
  fallbackUrl: '',
  clearPrimary: false,
  clearFallback: false,
  manualProxies: '',
  clearManual: false,
  directMode: false,
  manualAllowShared: true,
  latencyThresholdMs: 800,
}
const mountSettings = (overrides: Record<string, unknown> = {}) => mount(ProxySubscriptionsSettings, {
  props: { modelValue: draft, status, dirty: false, ...overrides },
  global: { plugins: [i18n] },
})

afterEach(() => { i18n.global.locale.value = 'zh-CN' })

describe('Proxy and subscription settings', () => {
  it('shows sanitized source status, counts and routing mode without stored URL', () => {
    const wrapper = mountSettings()
    expect(wrapper.text()).toContain('Primary provider')
    expect(wrapper.text()).toContain('可用节点')
    expect(wrapper.text()).toContain('主订阅')
    const metrics = wrapper.get('[data-source="primary"] dl')
    expect(metrics.classes()).toContain('grid-cols-3')
    expect(metrics.findAll('div')).toHaveLength(3)
    expect(metrics.text()).toContain('已导入节点4')
    expect(metrics.text()).toContain('可用节点3')
    expect(metrics.text()).toContain('不可用/不支持节点2')
    expect(wrapper.text()).toContain('含待检测、连接失败、延迟超阈值、已知的 IP 定位失败及不支持的格式。')
    expect(wrapper.get<HTMLInputElement>('#subscription-primary').element.value).toBe('')
    expect(wrapper.get('#subscription-primary').attributes('type')).toBe('password')
    expect(wrapper.html()).not.toContain('https://secret.example/sub')
    expect(wrapper.get('button.ui-btn-primary').attributes('disabled')).toBeDefined()
  })

  it('shows a placeholder instead of an empty metric when an older status omits a count', () => {
    const olderStatus = {
      ...status,
      primary: { ...status.primary, imported_count: undefined, unsupported_count: undefined },
    } as unknown as ProxySubscriptionSettings
    const wrapper = mountSettings({ status: olderStatus })
    expect(wrapper.get('[data-source="primary"] dl').text()).toContain('已导入节点—')
    expect(wrapper.get('[data-source="primary"] dl').text()).toContain('不可用/不支持节点—')
  })

  it('explains the combined unusable count in English', async () => {
    i18n.global.locale.value = 'en-US'
    await nextTick()
    const wrapper = mountSettings()
    expect(wrapper.get('[data-source="primary"] dl').text()).toContain('Unavailable / unsupported nodes2')
    expect(wrapper.text()).toContain('Includes pending probes, connection failures, latency above the threshold, known IP lookup failures, and unsupported formats.')
    expect(wrapper.text()).not.toMatch(/\p{Script=Han}/u)
  })

  it('emits replacement, manual proxies, direct mode and explicit clear edits', async () => {
    const wrapper = mountSettings({ dirty: true })
    await wrapper.get('#subscription-direct-mode').setValue(true)
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toMatchObject({ directMode: true })

    await wrapper.get('#subscription-manual').setValue('socks5://127.0.0.1:7890')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toMatchObject({ manualProxies: 'socks5://127.0.0.1:7890' })

    await wrapper.get('#subscription-manual-shared').setValue(false)
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toMatchObject({ manualAllowShared: false })

    await wrapper.get('#subscription-primary').setValue('http://127.0.0.1:25500/sub')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toMatchObject({ primaryUrl: 'http://127.0.0.1:25500/sub' })

    await wrapper.get('#subscription-primary-clear').setValue(true)
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toMatchObject({ clearPrimary: true, primaryUrl: '' })

    expect(wrapper.get('button.ui-btn-secondary').attributes('disabled')).toBeDefined()
    await wrapper.get('button.ui-btn-primary').trigger('click')
    expect(wrapper.emitted('save')).toHaveLength(1)
  })

  it('surfaces localized error hints for failed subscription status codes and labels direct mode clearly', async () => {
    const wrapper = mountSettings({
      status: {
        ...status,
        primary: { ...status.primary, status: 'SUBSCRIPTION_FETCH_FAILED' },
        route_mode: 'direct',
      },
    })
    expect(wrapper.text()).toContain('下载订阅内容失败')
    expect(wrapper.text()).toContain('账户正在直连')
    i18n.global.locale.value = 'en-US'
    await nextTick()
    expect(wrapper.text()).toContain('Failed to download subscription content')
    expect(wrapper.text()).toContain('Accounts are using direct connections')
    expect(wrapper.text()).not.toMatch(/\p{Script=Han}/u)
  })
})

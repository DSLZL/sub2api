import { flushPromises, shallowMount } from '@vue/test-utils'
import { beforeEach, expect, it, vi } from 'vitest'
import type { MonitorDimensions } from '@/api/channelMonitorV2'
import Select from '@/components/common/Select.vue'
import FilterMultiSelect from '@/features/channel-monitor-v2/FilterMultiSelect.vue'
import ChannelStatusV2View from '../ChannelStatusV2View.vue'

const mocks = vi.hoisted(() => ({
  query: {} as Record<string, string>,
  replace: vi.fn(),
  getDimensions: vi.fn(),
  getSnapshot: vi.fn(),
  getMatrix: vi.fn(),
  getModels: vi.fn(),
  showError: vi.fn(),
}))

vi.mock('@/api/channelMonitorV2', () => ({
  getDimensions: mocks.getDimensions,
  getSnapshot: mocks.getSnapshot,
  getMatrix: mocks.getMatrix,
  getModels: mocks.getModels,
}))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ isAdmin: false }) }))
vi.mock('@/stores/app', () => ({
  useAppStore: () => ({ cachedPublicSettings: {}, showError: mocks.showError }),
}))
vi.mock('vue-router', async (original) => ({
  ...await original<typeof import('vue-router')>(),
  useRoute: () => ({ query: mocks.query }),
  useRouter: () => ({ replace: mocks.replace }),
}))
vi.mock('vue-i18n', async (original) => ({
  ...await original<typeof import('vue-i18n')>(),
  useI18n: () => ({ t: (key: string) => key, te: () => false, locale: { value: 'en' } }),
}))

const dimensions: MonitorDimensions = {
  platforms: [{ value: 'openai', label: 'OpenAI', request_count: 0 }],
  groups: [{ id: 2, name: 'Visible A', platform: 'openai', request_count: 0 }],
  models: [{ value: 'shared-model', label: 'Shared', platform: 'openai', request_count: 0 }],
  default_matrix_group_by: 'platform_model',
}

function mountView() {
  return shallowMount(ChannelStatusV2View, {
    global: { stubs: { AppLayout: { template: '<main><slot /></main>' } } },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  mocks.query = {}
  mocks.getSnapshot.mockResolvedValue(null)
  mocks.getMatrix.mockResolvedValue(null)
  mocks.getModels.mockResolvedValue({ items: [] })
})

it('offers only public groups and defaults to platform and model', async () => {
  mocks.getDimensions.mockResolvedValue(dimensions)
  const wrapper = mountView()
  await flushPromises()

  const groups = wrapper.findAllComponents(FilterMultiSelect)
    .find((item) => item.props('label') === 'channelMonitorV2.filters.group')
  expect(groups?.props('options')).toEqual([{ value: '2', label: 'openai / Visible A' }])
  expect(mocks.getMatrix).toHaveBeenCalledWith(expect.objectContaining({ groupIds: [] }), 'platform_model', false, expect.any(AbortSignal))
  wrapper.unmount()
})

it('removes group filters and grouping modes when all names are hidden', async () => {
  mocks.getDimensions.mockResolvedValue({ ...dimensions, groups: [] })
  const wrapper = mountView()
  await flushPromises()

  expect(wrapper.findAllComponents(FilterMultiSelect).map((item) => item.props('label')))
    .not.toContain('channelMonitorV2.filters.group')
  const grouping = wrapper.findAllComponents(Select)
    .find((item) => item.props('placeholder') === 'channelMonitorV2.groupBy.label')
  expect(grouping?.props('options').map(({ value }) => value)).toEqual(['platform', 'platform_model'])
  wrapper.unmount()
})

it('validates a saved group before fetching metrics and preserves usable filters', async () => {
  mocks.query = { group: '3', group_by: 'platform_group', range: '24h', platform: 'openai', model: 'shared-model' }
  let resolveDimensions!: (value: MonitorDimensions) => void
  mocks.getDimensions.mockReturnValue(new Promise<MonitorDimensions>((resolve) => { resolveDimensions = resolve }))
  const wrapper = mountView()
  await flushPromises()
  expect(mocks.getSnapshot).not.toHaveBeenCalled()

  resolveDimensions(dimensions)
  await flushPromises()
  expect(mocks.getSnapshot).toHaveBeenCalledTimes(1)
  expect(mocks.getSnapshot).toHaveBeenCalledWith(
    { range: '24h', platforms: ['openai'], groupIds: [], models: ['shared-model'] },
    false,
    expect.any(AbortSignal),
  )
  expect(mocks.replace).toHaveBeenLastCalledWith(expect.objectContaining({
    query: expect.objectContaining({ group: undefined, group_by: 'platform_model', range: '24h' }),
  }))
  expect(mocks.showError).not.toHaveBeenCalled()
  wrapper.unmount()
})

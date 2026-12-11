import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import SubscriptionsView from '../SubscriptionsView.vue'

const { list, bulkAction, bulkAssign, assign, makeIndefinite, listUsers, showError } = vi.hoisted(() => ({
  list: vi.fn(), bulkAction: vi.fn(), bulkAssign: vi.fn(), assign: vi.fn(), makeIndefinite: vi.fn(), listUsers: vi.fn(), showError: vi.fn()
}))

vi.mock('@/api/admin', () => ({
  adminAPI: {
    subscriptions: { list, bulkAction, bulkAssign, assign, makeIndefinite },
    groups: { getAll: vi.fn().mockResolvedValue([]) },
    users: { list: listUsers }
  }
}))
vi.mock('@/stores/app', () => ({ useAppStore: () => ({ showError, showSuccess: vi.fn() }) }))
vi.mock('vue-i18n', async () => ({
  ...await vi.importActual<typeof import('vue-i18n')>('vue-i18n'),
  useI18n: () => ({ t: (key: string) => key })
}))

const rows = [
  { id: 1, user_id: 11, group_id: 1, status: 'active', expires_at: '2099-12-31T00:00:00Z', user: { email: 'active@example.com' } },
  { id: 2, user_id: 22, group_id: 1, status: 'expired', user: { email: 'expired@example.com' } },
  { id: 3, user_id: 33, group_id: 1, status: 'revoked', user: { email: 'revoked@example.com' } },
  { id: 4, user_id: 44, group_id: 1, status: 'active', expires_at: null }
]

function mountView() {
  return mount(SubscriptionsView, {
    global: {
      stubs: {
        AppLayout: { template: '<div><slot /></div>' },
        TablePageLayout: { template: '<div><slot name="filters" /><slot name="table" /><slot name="pagination" /></div>' },
        DataTable: {
          name: 'DataTable',
          props: ['data', 'selectedKeys'],
          emits: ['update:selectedKeys', 'sort'],
          template: '<div><div v-for="row in data" :key="row.id" :data-subscription-id="row.id"><slot name="cell-expires_at" :value="row.expires_at" /><slot name="cell-actions" :row="row" /></div></div>'
        },
        BaseDialog: { props: ['show'], template: '<div v-if="show"><slot /><slot name="footer" /></div>' },
        Pagination: true, Select: true, ConfirmDialog: true, Icon: true,
        GroupBadge: true, GroupOptionItem: true, EmptyState: true, Teleport: true, RouterLink: true
      }
    }
  })
}

let wrapper: ReturnType<typeof mountView>

beforeEach(async () => {
  vi.clearAllMocks()
  localStorage.clear()
  sessionStorage.clear()
  localStorage.setItem('auth_user', JSON.stringify({ id: 777 }))
  list.mockResolvedValue({ items: rows, total: 60, pages: 3 })
  wrapper = mountView()
  await flushPromises()
})
afterEach(() => {
  wrapper.unmount()
  vi.useRealTimers()
})

async function select(ids: number[]) {
  wrapper.getComponent({ name: 'DataTable' }).vm.$emit('update:selectedKeys', ids)
  await flushPromises()
}

describe('subscription bulk operations', () => {
  it('uses eligible selected rows and retains failures and untouched selections after a partial result', async () => {
    bulkAction.mockResolvedValue({ success_count: 1, failed_count: 1, results: [
      { subscription_id: 1, success: true },
      { subscription_id: 2, success: false, error: 'Cannot adjust this subscription' }
    ] })
    await select([1, 2, 3])
    await wrapper.get('[data-test="bulk-extend"]').trigger('click')
    const form = wrapper.get('#bulk-subscription-action-form')
    expect(form.text()).toContain('active@example.com')
    expect(form.text()).toContain('expired@example.com')
    expect(form.text()).not.toContain('revoked@example.com')
    await form.trigger('submit')
    await flushPromises()

    expect(bulkAction).toHaveBeenCalledWith({ subscription_ids: [1, 2], action: 'extend', days: 30 }, expect.any(String))
    expect(wrapper.getComponent({ name: 'DataTable' }).props('selectedKeys')).toEqual([2, 3])
    expect(form.text()).toContain('Cannot adjust this subscription')
    expect(list).toHaveBeenCalledTimes(2)
  })

  it('disables operations that do not apply to the selected status', async () => {
    await select([3])
    for (const action of ['extend', 'reset_quota', 'revoke']) {
      expect(wrapper.get(`[data-test="bulk-${action}"]`).attributes('disabled')).toBeDefined()
    }
    expect(wrapper.get('[data-test="bulk-restore"]').attributes('disabled')).toBeUndefined()
  })

  it('clears selection on pagination, sorting, and filters and rejects IDs outside the visible page', async () => {
    await select([1, 999])
    expect(wrapper.getComponent({ name: 'DataTable' }).props('selectedKeys')).toEqual([1])
    wrapper.getComponent({ name: 'Pagination' }).vm.$emit('update:page', 2)
    await flushPromises()
    expect(wrapper.getComponent({ name: 'DataTable' }).props('selectedKeys')).toEqual([])
    await select([2])
    wrapper.getComponent({ name: 'DataTable' }).vm.$emit('sort', 'status', 'asc')
    await flushPromises()
    expect(wrapper.getComponent({ name: 'DataTable' }).props('selectedKeys')).toEqual([])
    await select([3])
    wrapper.findAllComponents({ name: 'Select' })[0]!.vm.$emit('change')
    await flushPromises()
    expect(wrapper.getComponent({ name: 'DataTable' }).props('selectedKeys')).toEqual([])
  })

  it.each([false, true])('assigns multiple users once and retries only failed users (indefinite: %s)', async (indefinite) => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    await wrapper.findAll('button').find(button => button.text() === 'admin.subscriptions.assignSubscription')!.trigger('click')
    const form = wrapper.get('#assign-subscription-form')
    await form.get('input[type="checkbox"]').setValue(true)
    if (indefinite) await form.get('input[name="never_expires"]').setValue(true)
    const term = indefinite ? { never_expires: true } : { validity_days: 30 }
    expect(form.find('input[type="number"]').exists()).toBe(!indefinite)
    form.getComponent({ name: 'Select' }).vm.$emit('update:modelValue', 7)
    const search = form.get('[data-assign-user-search] input')
    for (const id of [11, 22]) {
      listUsers.mockResolvedValue({ items: [{ id, email: `user${id}@example.com` }] })
      await search.trigger('focus')
      await search.setValue(`user${id}`)
      await vi.advanceTimersByTimeAsync(300)
      await flushPromises()
      await form.get('[data-assign-user-search] button').trigger('click')
    }
    expect(form.get('[data-test="assign-users"]').text()).toContain('user11@example.com')
    expect(form.get('[data-test="assign-users"]').text()).toContain('user22@example.com')
    let resolveAssign!: (result: unknown) => void
    bulkAssign.mockReturnValueOnce(new Promise(resolve => { resolveAssign = resolve }))
    await form.trigger('submit')
    await form.trigger('submit')
    expect(bulkAssign).toHaveBeenCalledTimes(1)
    expect(bulkAssign).toHaveBeenCalledWith({ user_ids: [11, 22], group_id: 7, ...term })
    resolveAssign({ success_count: 1, failed_count: 1, subscriptions: [{ user_id: 11 }], errors: ['User 22: conflict'] })
    await flushPromises()
    expect(form.get('[data-test="assign-users"]').text()).not.toContain('user11@example.com')
    expect(form.get('[data-test="assign-users"]').text()).toContain('user22@example.com')
    expect(form.get('[data-test="batch-assign-result"]').text()).toContain('User 22: conflict')
    bulkAssign.mockResolvedValueOnce({ success_count: 1, failed_count: 0, subscriptions: [{ user_id: 22 }], errors: [] })
    await form.trigger('submit')
    await flushPromises()
    expect(bulkAssign).toHaveBeenLastCalledWith({ user_ids: [22], group_id: 7, ...term })
    expect(form.find('[data-test="assign-users"]').exists()).toBe(false)
  })

  async function openSingleIndefiniteAssignment() {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    await wrapper.findAll('button').find(button => button.text() === 'admin.subscriptions.assignSubscription')!.trigger('click')
    const form = wrapper.get('#assign-subscription-form')
    form.getComponent({ name: 'Select' }).vm.$emit('update:modelValue', 7)
    listUsers.mockResolvedValue({ items: [{ id: 11, email: 'user11@example.com' }] })
    const search = form.get('[data-assign-user-search] input')
    await search.trigger('focus')
    await search.setValue('user11')
    await vi.advanceTimersByTimeAsync(300)
    await flushPromises()
    await form.get('[data-assign-user-search] button').trigger('click')
    await form.get('input[name="never_expires"]').setValue(true)
    return form
  }

  it('assigns a single indefinite subscription with no days in the request', async () => {
    const form = await openSingleIndefiniteAssignment()
    assign.mockResolvedValue({})
    await form.trigger('submit')
    await flushPromises()
    expect(assign).toHaveBeenCalledWith({ user_id: 11, group_id: 7, never_expires: true })
  })

  it.each([
    { timing: 'before assigning', concurrent: false },
    { timing: 'after a concurrent assignment', concurrent: true }
  ])('asks for confirmation to convert $timing', async ({ concurrent }) => {
    const finite = { ...rows[0], id: 77, group_id: 7 }
    const matching = { items: [finite], total: 1, pages: 1 }
    const form = await openSingleIndefiniteAssignment()
    if (concurrent) {
      list.mockResolvedValueOnce({ items: [], total: 0, pages: 0 })
      assign.mockRejectedValueOnce({
        reason: 'SUBSCRIPTION_ASSIGN_CONFLICT',
        metadata: { conflict_reason: 'validity_days_mismatch' }
      })
    }
    list.mockResolvedValueOnce(matching)
    await form.trigger('submit')
    await flushPromises()

    const confirmation = () => wrapper.findAllComponents({ name: 'ConfirmDialog' })
      .find(dialog => dialog.props('show') && dialog.props('title') === 'admin.subscriptions.makeIndefinite')!
    expect(list).toHaveBeenLastCalledWith(1, 1, { user_id: 11, group_id: 7, status: 'active' })
    expect(assign).toHaveBeenCalledTimes(concurrent ? 1 : 0)
    expect(makeIndefinite).not.toHaveBeenCalled()
    expect(showError).not.toHaveBeenCalled()
    expect(confirmation().props('message')).toBe('admin.subscriptions.makeIndefiniteFromAssignConfirm')
    expect(wrapper.find('#assign-subscription-form').exists()).toBe(false)

    confirmation().vm.$emit('cancel')
    await flushPromises()
    expect(makeIndefinite).not.toHaveBeenCalled()
    const reopened = wrapper.get('#assign-subscription-form')
    expect((reopened.get('input[name="never_expires"]').element as HTMLInputElement).checked).toBe(true)

    list.mockResolvedValueOnce(matching)
    await reopened.trigger('submit')
    await flushPromises()
    makeIndefinite.mockResolvedValue({})
    confirmation().vm.$emit('confirm')
    await flushPromises()
    expect(makeIndefinite).toHaveBeenCalledTimes(1)
    expect(makeIndefinite).toHaveBeenCalledWith(77)
    expect(assign).toHaveBeenCalledTimes(concurrent ? 1 : 0)
    expect(confirmation()).toBeUndefined()
    expect(wrapper.find('#assign-subscription-form').exists()).toBe(false)
  })

  it('shows the indefinite term and offers conversion for an active finite subscription', async () => {
    const indefinite = wrapper.get('[data-subscription-id="4"]')
    expect(indefinite.text()).toContain('admin.subscriptions.noExpiration')
    expect(indefinite.text()).toContain('admin.subscriptions.revoke')
    expect(indefinite.text()).not.toContain('admin.subscriptions.adjust')
    expect(indefinite.text()).not.toContain('admin.subscriptions.makeIndefinite')

    const finite = wrapper.get('[data-subscription-id="1"]')
    await finite.findAll('button').find(button => button.text() === 'admin.subscriptions.makeIndefinite')!.trigger('click')
    const confirm = wrapper.findAllComponents({ name: 'ConfirmDialog' })
      .find(dialog => dialog.props('show') && dialog.props('title') === 'admin.subscriptions.makeIndefinite')
    expect(confirm).toBeDefined()
    makeIndefinite.mockResolvedValue({})
    list.mockResolvedValueOnce({ items: [{ ...rows[0], expires_at: null }], total: 1, pages: 1 })
    confirm!.vm.$emit('confirm')
    await flushPromises()
    expect(makeIndefinite).toHaveBeenCalledWith(1)
    expect(wrapper.get('[data-subscription-id="1"]').text()).toContain('admin.subscriptions.noExpiration')
  })
})

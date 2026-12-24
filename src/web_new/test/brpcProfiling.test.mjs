import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'

const endpoint = '/brpc_profiling/knowledge/kb-1'
const first = { log_id: 'lf-1', source_file: '采样 +&.log' }
const second = { log_id: 'lf-2', source_file: first.source_file }
const unnamed = { log_id: 'lf-2', source_file: null }
const files = [first, second, unnamed]
const samples = (file, count, options = files) =>
  Response.json({
    code: 200,
    result: {
      files: options,
      rows: [{ ...file, interface_name: 'Send', success_count: count }],
    },
  })
const missing = () =>
  Response.json({ code: 404, message: 'UBSocket profiling 数据不存在' }, { status: 404 })

let server
let state
before(async () => {
  // 复用项目的 TOML 和 import.meta.env 转换，直接测试总览状态及其 HTTP 请求。
  server = await createServer({
    root: fileURLToPath(new URL('..', import.meta.url)),
    mode: 'test',
    server: { middlewareMode: true, watch: null, hmr: false },
    optimizeDeps: { noDiscovery: true },
  })
  const { useOverviewData } = await server.ssrLoadModule('/src/composables/useOverviewData.ts')
  state = useOverviewData({
    getAsset: () => ({ id: 'kb-1' }),
    getLogFiles: () => [{ id: 'lf-1', log_type: 'UBSocket', overall_status: 'successful' }],
  })
})
after(() => server.close())

const select = (file) => {
  state.brpcSelectedFileKey.value = file ? state.brpcFileKey(file) : ''
  return state.loadBrpcProfiling()
}

test('默认加载首个采样，切换同名文件或空文件名时按日志包和源文件重新查询', async (t) => {
  const responses = [samples(first, 10), samples(second, 20), samples(unnamed, 30)]
  const fetch = t.mock.method(globalThis, 'fetch', async () => responses.shift())
  await select()
  assert.equal(state.brpcSelectedFileKey.value, state.brpcFileKey(first))
  assert.equal(state.brpcKpi.value.totalReq, 10)
  await select(second)
  assert.equal(state.brpcKpi.value.totalReq, 20)
  await select(unnamed)
  assert.equal(state.brpcKpi.value.totalReq, 30)
  const paths = fetch.mock.calls.map(({ arguments: [url] }) => new URL(url, 'http://localhost'))
  assert.equal(paths.length, 3)
  assert.equal(paths[0].pathname + paths[0].search, endpoint)
  assert.deepEqual(Object.fromEntries(paths[1].searchParams), second)
  assert.deepEqual(Object.fromEntries(paths[2].searchParams), { log_id: 'lf-2', source_file: '' })
})

test('文件已删除或不在新列表时重新获取默认文件和采样', async (t) => {
  const responses = [
    missing(),
    samples(first, 11, [first]),
    samples(first, 0, [first]),
    samples(first, 12, [first]),
  ]
  const fetch = t.mock.method(globalThis, 'fetch', async () => responses.shift())
  for (const count of [11, 12]) {
    state.brpcProfilingFiles.value = files
    await select(second)
    assert.equal(state.brpcSelectedFileKey.value, state.brpcFileKey(first))
    assert.equal(state.brpcKpi.value.totalReq, count)
    assert.equal(state.brpcMonitorError.value, '')
    assert.ok(fetch.mock.calls.at(-1).arguments[0].endsWith(endpoint))
  }
})

test('迟到的采样和不存在的旧文件均不能覆盖新选择或触发回退', async (t) => {
  state.brpcProfilingFiles.value = files
  const pending = []
  const fetch = t.mock.method(
    globalThis,
    'fetch',
    () => new Promise((resolve) => pending.push(resolve)),
  )
  const old = select(first)
  const removed = select(second)
  const latest = select(unnamed)
  pending[2](samples(unnamed, 30))
  await latest
  pending[0](samples(first, 10))
  pending[1](missing())
  await Promise.all([old, removed])
  assert.equal(fetch.mock.callCount(), 3)
  assert.equal(state.brpcSelectedFileKey.value, state.brpcFileKey(unnamed))
  assert.equal(state.brpcKpi.value.totalReq, 30)
  assert.equal(state.brpcLoading.value, false)
})

test('查询失败保留文件选项，资产无采样时清空选择并显示空态', async (t) => {
  state.brpcProfilingFiles.value = files
  const responses = [Response.json({ message: '查询失败' }, { status: 500 }), missing(), missing()]
  t.mock.method(globalThis, 'fetch', async () => responses.shift())
  await select(second)
  assert.equal(state.brpcMonitorError.value, '查询失败')
  assert.equal(state.brpcProfilingFiles.value.length, files.length)
  assert.equal(state.brpcHasRows.value, false)
  await select(first)
  assert.equal(state.brpcMonitorError.value, '')
  assert.deepEqual(state.brpcProfilingFiles.value, [])
  assert.equal(state.brpcSelectedFileKey.value, '')
})

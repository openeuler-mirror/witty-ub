import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { setImmediate } from 'node:timers/promises'
import test from 'node:test'
import ts from 'typescript'
import { ref } from 'vue'

const app = readFileSync(new URL('../src/App.vue', import.meta.url), 'utf8')
const script = app.match(/<script setup lang="ts">([\s\S]*?)<\/script>/)[1]
const names = [
  'latencyTraceIdsWithFault',
  'checkLatencyTracesForFault',
  'getTraceTags',
  'selectedAggregatedEvent',
  'detailParseResults',
  'isDetailParseResultsLoading',
  'isDetailTraceFaultTagsLoading',
  'detailParseResultsError',
  'detailParseResultsPage',
  'detailParseResultsTotal',
  'detailParseResultTraceIdQuery',
  'loadDetailParseResults',
]
const source = ts.createSourceFile('App.ts', script, ts.ScriptTarget.Latest, true)
const declarations = source.statements.filter(
  (statement) =>
    ts.isVariableStatement(statement) &&
    statement.declarationList.declarations.some((declaration) =>
      names.includes(declaration.name.getText(source)),
    ),
)
assert.equal(declarations.length, names.length)
const { outputText } = ts.transpileModule(
  declarations.map((item) => item.getText(source)).join('\n'),
  {
    compilerOptions: { target: ts.ScriptTarget.ES2022 },
  },
)
const createDetail = new Function(
  'ref',
  'request',
  `
  const selectedAssetId = ref('asset-1')
  const selectedOperation = ref('get')
  const detailParseResultsPageSize = 10
  const detailParseResultSort = {
    getSortFields: ref([]),
    getAbortSignal: () => undefined,
    releaseSortLock: () => {},
  }
  ${outputText}
  return { ${names.join(', ')} }
`,
)

const setup = () => {
  const pendingTags = new Map()
  const detail = createDetail(ref, (path, init) => {
    const body = JSON.parse(init.body)
    if (path === '/log_parse_result/list') {
      return Promise.resolve({
        total: 12,
        log_parse_results: [{ trace_id: `trace-${body.page_num}` }],
      })
    }
    assert.equal(path, '/log_failure_event_result/list_trace_events')
    const [traceId] = body.trace_ids
    return new Promise((resolve, reject) => {
      pendingTags.set(traceId, {
        resolve: () => resolve({ trace_failure_event_results: [{ trace_id: traceId }] }),
        reject,
      })
    })
  })
  const event = { id: 'event-1', operation: 'GET' }
  detail.selectedAggregatedEvent.value = event
  return { detail, event, pendingTags }
}

test('异常 Trace 先展示时延标签，故障查询返回后补上通断标签并停止加载', async () => {
  const { detail, event, pendingTags } = setup()
  await detail.loadDetailParseResults(event, 1)
  assert.equal(detail.isDetailParseResultsLoading.value, false)
  assert.equal(detail.isDetailTraceFaultTagsLoading.value, true)
  assert.deepEqual(
    detail.getTraceTags('trace-1', 'latency').map((tag) => tag.label),
    ['时延'],
  )

  pendingTags.get('trace-1').resolve()
  await setImmediate()

  assert.equal(detail.isDetailTraceFaultTagsLoading.value, false)
  assert.deepEqual(
    detail.getTraceTags('trace-1', 'latency').map((tag) => tag.label),
    ['时延', '通断'],
  )
})

test('翻页后忽略上一页的故障标签，当前页查询失败也会停止加载', async () => {
  const { detail, event, pendingTags } = setup()
  await detail.loadDetailParseResults(event, 1)
  await detail.loadDetailParseResults(event, 2)

  pendingTags.get('trace-1').resolve()
  await setImmediate()
  assert.equal(detail.isDetailTraceFaultTagsLoading.value, true)
  assert.equal(detail.latencyTraceIdsWithFault.value.size, 0)

  pendingTags.get('trace-2').reject(new Error('标签查询失败'))
  await setImmediate()
  assert.equal(detail.isDetailTraceFaultTagsLoading.value, false)
  assert.deepEqual(
    detail.getTraceTags('trace-2', 'latency').map((tag) => tag.label),
    ['时延'],
  )
})

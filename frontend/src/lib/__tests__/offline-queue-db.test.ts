/** 离线队列参考图持久化 tests（P1-12）。fake-indexeddb 提供真 IDB。 */
import 'fake-indexeddb/auto'

import { describe, expect, it } from 'vitest'

import {
  OfflineFilesUnavailableError,
  deleteOfflineFiles,
  loadOfflineFiles,
  restoreOfflineParams,
  saveOfflineFiles,
  splitOfflineParams,
} from '../offline-queue-db'

function makeFile(name: string, content: string): File {
  return new File([content], name, { type: 'image/png' })
}

describe('offline-queue-db', () => {
  it('参考图存取往返：名字/类型/内容一致，删除后取不到', async () => {
    const id = `offline-test-${Date.now()}`
    const files = [makeFile('ref-a.png', 'aaa'), makeFile('ref-b.png', 'bbb')]
    await saveOfflineFiles(id, files)
    const loaded = await loadOfflineFiles(id)
    expect(loaded?.map(f => f.name)).toEqual(['ref-a.png', 'ref-b.png'])
    expect(loaded?.map(f => f.type)).toEqual(['image/png', 'image/png'])
    expect(await loaded![0].text()).toBe('aaa')
    expect(await loaded![1].text()).toBe('bbb')
    await deleteOfflineFiles(id)
    expect(await loadOfflineFiles(id)).toBeNull()
  })

  it('取不存在的 id 返回 null（图丢了），不抛错', async () => {
    expect(await loadOfflineFiles('offline-missing-id')).toBeNull()
  })

  it('split/restore：剥离与组装互逆；无图时原样返回', () => {
    const params = { prompt: 'cat', modelId: 'm1', refImages: [makeFile('r.png', 'x')] }
    const { serializable, files } = splitOfflineParams(params)
    expect('refImages' in serializable).toBe(false)
    expect((serializable as any).prompt).toBe('cat')
    expect(files).toHaveLength(1)
    const restored = restoreOfflineParams(serializable, files)
    expect(restored.refImages).toHaveLength(1)
    expect(restoreOfflineParams(serializable, [])).toEqual(serializable)
  })

  it('IndexedDB 不可用时：存抛错、取回 null（调用方据此阻止静默提交）', async () => {
    const real = (globalThis as any).indexedDB
    delete (globalThis as any).indexedDB
    try {
      await expect(saveOfflineFiles('x', [makeFile('r.png', 'x')])).rejects.toBeInstanceOf(
        OfflineFilesUnavailableError,
      )
      expect(await loadOfflineFiles('x')).toBeNull()
    } finally {
      ;(globalThis as any).indexedDB = real
    }
  })
})

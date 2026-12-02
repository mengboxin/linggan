/**
 * 移动端离线队列的参考图持久化 lib/offline-queue-db.ts（P1-12）。
 *
 * 背景：离线时 generate() 把参考图（File 对象）直接丢了，只在
 * localStorage 里存了个 refImageCount；联网重放时静默按纯文生图提交，
 * 用户拿到一张完全不对的图还不知道为什么。File/Blob 不能进
 * localStorage（且 2026-10-14 已有 localStorage 被 2.7MB 图片撑爆
 * 的教训），所以参考图存 IndexedDB，localStorage 只留元数据。
 *
 * 约定：localStorage 队列条目带 offlineId（即离线占位任务的 taskId）；
 * IndexedDB 里以 offlineId 为键存 File 数组。重放时取不到图（库不可
 * 用、记录丢失）一律视为“图丢了”，调用方不得静默提交，必须明确
 * 告诉用户并阻止提交。
 */

export class OfflineFilesUnavailableError extends Error {
  constructor(message = '参考图本地存储不可用') {
    super(message)
    this.name = 'OfflineFilesUnavailableError'
  }
}

const DB_NAME = 'linggan-offline'
const STORE_NAME = 'ref-images'
const MAX_OFFLINE_FILES_BYTES = 100 * 1024 * 1024

function openDb(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    if (typeof indexedDB === 'undefined') {
      reject(new OfflineFilesUnavailableError('当前环境不支持 IndexedDB'))
      return
    }
    const request = indexedDB.open(DB_NAME, 1)
    request.onupgradeneeded = () => {
      if (!request.result.objectStoreNames.contains(STORE_NAME)) {
        request.result.createObjectStore(STORE_NAME, { keyPath: 'id' })
      }
    }
    request.onsuccess = () => resolve(request.result)
    request.onerror = () =>
      reject(new OfflineFilesUnavailableError('打开本地图库失败'))
  })
}

function run<T>(fn: (store: IDBObjectStore) => IDBRequest<any>): Promise<T> {
  // IDBRequest 对泛型是不变的（onerror/onsuccess 的 this 类型导致），
  // put 返 IDBValidKey、delete 返 undefined、get 返记录，无法用一个
  // 具体泛型接住，fn 的返回值只能写 any，结果再按 T 收。
  return openDb().then(
    db =>
      new Promise<T>((resolve, reject) => {
        const tx = db.transaction(STORE_NAME, 'readwrite')
        const request = fn(tx.objectStore(STORE_NAME))
        request.onsuccess = () => resolve(request.result as T)
        request.onerror = () =>
          reject(new OfflineFilesUnavailableError('读写本地图库失败'))
        tx.oncomplete = () => db.close()
        tx.onerror = () => db.close()
      }),
  )
}

/** 存参考图。总量超限或库不可用时抛错，调用方不得静默入队。
 *  File 以 {name, type, data: ArrayBuffer} 的显式形状存：字节是值
 *  类型，结构化克隆处处可靠（不依赖 Blob/File 本身的克隆行为）；
 *  取回时再重建 File。 */
export async function saveOfflineFiles(
  offlineId: string,
  files: File[],
): Promise<void> {
  const total = files.reduce((sum, f) => sum + (f.size || 0), 0)
  if (total > MAX_OFFLINE_FILES_BYTES) {
    throw new OfflineFilesUnavailableError(
      `参考图过大（${Math.round(total / 1024 / 1024)}MB），无法离线保存`,
    )
  }
  const stored = await Promise.all(
    files.map(async f => ({
      name: f.name,
      type: f.type,
      data: await f.arrayBuffer(),
    })),
  )
  await run<void>(store => store.put({ id: offlineId, files: stored }))
}

/** 取参考图。返回 null 表示库不可用或记录不存在（图丢了）。 */
export async function loadOfflineFiles(
  offlineId: string,
): Promise<File[] | null> {
  try {
    const record = await run<
      | {
          id: string
          files: { name: string; type: string; data: ArrayBuffer }[]
        }
      | undefined
    >(store => store.get(offlineId))
    if (!record || !Array.isArray(record.files)) return null
    return record.files.map(
      f => new File([f.data], f.name, { type: f.type }),
    )
  } catch (e) {
    if (e instanceof OfflineFilesUnavailableError) return null
    return null
  }
}

/** 删参考图。失败只吞掉（不阻塞提交流程）。 */
export async function deleteOfflineFiles(offlineId: string): Promise<void> {
  try {
    await run<void>(store => store.delete(offlineId))
  } catch {
    // 孤儿记录最多占一点空间，下次同名写入会覆盖，不阻塞主流程
  }
}

/** 从提交参数里剥离 File 对象，只留可进 localStorage 的元数据。 */
export function splitOfflineParams<T extends { refImages?: File[] }>(params: T): {
  serializable: Omit<T, 'refImages'>
  files: File[]
} {
  const { refImages, ...serializable } = params
  return { serializable, files: refImages ?? [] }
}

/** 重放时把取回的 File 组装回提交参数。 */
export function restoreOfflineParams<T extends { refImages?: File[] }>(
  entry: Omit<T, 'refImages'>,
  files: File[],
): T {
  if (files.length === 0) return entry as T
  return { ...entry, refImages: files } as T
}

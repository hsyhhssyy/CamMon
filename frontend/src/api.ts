export type Device = { id: string; name: string; share: string; username: string; retention_days: number; enabled: number; password?: string }
export type Recording = { id: number; device_id: string; device_name: string; path: string; channel: string; day: string; start: number; end: number; kind: 'original' | 'archive'; state: string; size: number; error: string | null; duration: number | null; thumbnail_path: string | null; thumbnail_error: string | null }
export type Storage = { protocol: 'local' | 'smb' | 'nfs'; address: string; username: string; password?: string | null; has_password?: boolean; domain: string; encrypt: boolean; nfs_version: 3 | 4; uid: number; gid: number }
export type Job = { id: string; day: string; channel: string; device_id: string; status: string; error: string | null }
export type MetadataStatus = { configured: boolean; connected: boolean; schema: string; pending_rows: number; last_sync: number | null; error: string | null }
export type Status = { storage_configured: boolean; cache_bytes: number; cache_available_bytes: number; cache_limit_bytes: number; cache_error: string | null; pending_files: number; writing_handles: number; protocol_error: string | null; worker_error: string | null; alerts: { id: number; path: string; error: string }[]; jobs: Job[]; metadata: MetadataStatus; discovery: { mode: 'pending' | 'internal' | 'external' | 'disabled'; message: string } }
export type Statistics = { count: number; bytes: number; groups: { day: string; kind: string; count: number; bytes: number }[] }
export type FilePage = { items: Recording[]; count: number; bytes: number }
export type PathOwnership = { root: string; path: string; exists: boolean; kind: 'directory' | 'file' | 'missing'; status: 'owned' | 'unassigned' | 'container' | 'conflict'; owners: { device_id: string; device_name: string }[]; bindings: { path: string; device_id: string; source: string }[]; recording_ids: number[] }
export type ImportFolders = { root: string; path: string; parent: string | null; ownership: PathOwnership; folders: { name: string; path: string; ownership: PathOwnership }[] }
export type ImportItem = { path: string; status: 'ready' | 'ignored' | 'imported' | 'duplicate' | 'skipped' | 'failed'; reason?: string | null; day?: string; channel?: string; size?: number; expired?: boolean; start?: number; end?: number; duration?: number | null; thumbnail_key?: string }
export type ImportReport = { folder: string; device_id: string; recursive: boolean; total: number; importable: number; imported: number; duplicates: number; copies: number; ignored?: number; skipped: number; failed: number; bytes: number; expired: number; items: ImportItem[]; preview_id?: string; offset?: number; limit?: number }
export type ImportJob = { id: string; folder: string; device_id: string; device_name: string; recursive: boolean; status: 'running' | 'completed' | 'failed'; created_at: number; finished_at: number | null; total_files: number | null; current_path: string | null; report: ImportReport | null; error: string | null }

export function ownershipText(ownership: PathOwnership): string {
  const names = ownership.owners.map(owner => owner.device_name).join('、')
  if (ownership.status === 'owned') return `归属摄像机：${names}`
  if (ownership.status === 'conflict') return `历史归属冲突：${names}`
  if (ownership.status === 'container') return `公共父目录，子目录或文件归属：${names}`
  return '尚未归属摄像机'
}

export async function api<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch('/api' + path, {
    method, credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', 'X-CamMon-Request': '1' },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
  })
  let data
  try { data = await response.json() }
  catch {
    throw Object.assign(new Error(`无法读取服务器响应（HTTP ${response.status}），请稍后重试`), { status: response.status })
  }
  if (!response.ok) {
    const detail = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail ?? '请求失败')
    const error = new Error(detail) as Error & { status: number }
    error.status = response.status
    throw error
  }
  return data as T
}

export function bytes(value: number): string {
  if (value < 1024) return `${value} B`
  const units = ['KiB', 'MiB', 'GiB', 'TiB']
  let number = value / 1024, i = 0
  while (number >= 1024 && i < units.length - 1) { number /= 1024; i++ }
  return `${number.toFixed(number >= 100 ? 0 : 2)} ${units[i]}`
}

export function datetime(value: number) {
  return new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'medium', hour12: false }).format(value * 1000)
}

export function duration(value: number): string {
  const seconds = Math.round(value)
  if (seconds < 60) return `${seconds} 秒`
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`
  return `${Math.floor(seconds / 3600)} 小时 ${Math.floor(seconds % 3600 / 60)} 分`
}

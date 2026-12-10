import { test, expect } from './fixtures'
import type { Job } from '../src/api'

test('failed archives stay visible and can be retried manually before the daily retry', async ({ page, context }) => {
  const job: Job = {
    id: 'failed-archive', device_id: 'camera', channel: '00', day: '2025-08-03',
    status: 'failed', error: '源录像包含损坏数据包',
  }
  let retries = 0
  await context.route('**/api/status', async route => {
    const response = await route.fetch()
    const data = await response.json()
    await route.fulfill({ response, json: { ...data, jobs: [job] } })
  })
  await context.route('**/api/jobs/failed-archive/retry', async route => {
    expect(route.request().method()).toBe('POST')
    expect(route.request().headers()['x-cammon-request']).toBe('1')
    retries += 1
    job.status = 'queued'
    await route.fulfill({ json: { ok: true } })
  })
  await page.goto('/')
  await page.getByLabel('密码', { exact: true }).fill('browser-test-password')
  await page.getByRole('button', { name: '登录', exact: true }).click()
  const row = page.getByRole('row').filter({ hasText: job.day })
  await expect(row).toContainText('失败 · 待重试')
  await expect(row).toContainText(job.error!)
  await expect(row.getByRole('button', { name: '重试', exact: true })).toBeVisible()
  await page.reload()
  await expect(row).toContainText('失败 · 待重试')
  expect(retries).toBe(0)
  await row.getByRole('button', { name: '重试', exact: true }).click()
  await expect(row).toContainText('等待归档')
  await expect(row.getByRole('button', { name: '重试', exact: true })).toHaveCount(0)
  await expect(page.getByRole('status')).toContainText('任务已重新入队')
  expect(retries).toBe(1)
})

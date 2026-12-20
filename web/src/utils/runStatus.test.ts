import { test, expect } from 'bun:test'
import { runStatusText, runStatusType } from './runStatus'

test('runStatus maps backend run statuses to shared Chinese labels', () => {
  expect(runStatusText('success')).toBe('成功')
  expect(runStatusText('error')).toBe('失败')
  expect(runStatusText('skipped')).toBe('已跳过')
  expect(runStatusText('running')).toBe('进行中')
  expect(runStatusText('pending')).toBe('排队中')
  expect(runStatusText('queued')).toBe('排队中')
  expect(runStatusText('cancelled')).toBe('已取消')
  expect(runStatusText('canceled')).toBe('已取消')
  expect(runStatusText(null)).toBe('未知')
  expect(runStatusText(undefined)).toBe('未知')
  expect(runStatusText('mystery')).toBe('未知（mystery）')

  expect(runStatusType('success')).toBe('success')
  expect(runStatusType('error')).toBe('danger')
  expect(runStatusType('skipped')).toBe('info')
  expect(runStatusType('running')).toBe('warning')
  expect(runStatusType('pending')).toBe('info')
  expect(runStatusType(null)).toBe('info')
})

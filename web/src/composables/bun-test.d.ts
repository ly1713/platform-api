// Minimal ambient declaration so `tsc --noEmit` accepts tests run by `bun test`
// without adding a test framework / type dependency to the web bundle.
declare module 'bun:test' {
  export function test(name: string, fn: () => void | Promise<void>): void
  export function expect(value: unknown): any
}

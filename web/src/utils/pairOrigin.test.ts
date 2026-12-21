/**
 * Run with: node_modules/.bin/esbuild src/utils/pairOrigin.test.ts --bundle --platform=node \
 *           --format=esm --outfile=/tmp/pairOrigin.test.mjs && node /tmp/pairOrigin.test.mjs
 */
import { isLocalOrPrivateHost, isPlainHttpOrigin, pairOrigin } from './pairOrigin'

const allowed: string[] = [
  'https://cai.example.com',
  'https://cai.example.com:8443',
  'http://127.0.0.1:9100',
  'http://127.0.0.2:9100',
  'http://[::1]:9100',
  'http://192.168.2.4:9100',
  'http://10.0.0.8:9100',
  'http://172.16.0.1:9100',
  'http://172.31.255.254:9100',
]
for (const origin of allowed) {
  const got = pairOrigin(origin)
  if (got !== new URL(origin).origin) throw new Error(`pairOrigin(${origin}) = ${JSON.stringify(got)}`)
}

const rejected: string[] = [
  'http://example.com',
  'http://8.8.8.8:9100',
  'http://172.32.0.1:9100',
  'http://192.169.0.1:9100',
  'http://192.168.256.1:9100',
  'ftp://192.168.2.4:9100',
  'not a url',
  '',
]
for (const origin of rejected) {
  const got = pairOrigin(origin)
  if (got !== '') throw new Error(`pairOrigin(${JSON.stringify(origin)}) = ${JSON.stringify(got)}, expected ''`)
}

const hosts: Array<[string, boolean]> = [
  ['192.168.2.4', true],
  ['10.1.2.3', true],
  ['172.20.0.1', true],
  ['127.0.0.1', true],
  ['::1', true],
  ['[::1]', true],
  ['8.8.8.8', false],
  ['192.168.1', false],
  ['example.com', false],
  ['192.168.2.4.example.com', false],
]
for (const [host, expected] of hosts) {
  if (isLocalOrPrivateHost(host) !== expected) {
    throw new Error(`isLocalOrPrivateHost(${JSON.stringify(host)}) !== ${expected}`)
  }
}

for (const [origin, expected] of [
  ['http://192.168.2.4:9100', true],
  ['https://cai.example.com', false],
  ['', false],
] as Array<[string, boolean]>) {
  if (isPlainHttpOrigin(origin) !== expected) {
    throw new Error(`isPlainHttpOrigin(${JSON.stringify(origin)}) !== ${expected}`)
  }
}

console.log(`pairOrigin OK (${allowed.length + rejected.length} origins)`)

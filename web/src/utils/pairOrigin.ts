/**
 * 「用星算助手一键导入」允许的页面来源。
 *
 * 星采页面只在 HTTPS，或本机回环 / 局域网私有网段的 HTTP 上给出一键导入：
 * 桌面端只接收这两类地址（见星算桌面端 externalDeeplink.ts / external_source.py）。
 * 公网 HTTP 会把一次性授权码和换回来的只读密钥裸放在链路上，必须拒绝。
 */
function isPrivateIpv4(host: string): boolean {
  const match = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host)
  if (!match) return false
  const octets = match.slice(1).map(Number)
  if (octets.some((n) => n > 255)) return false
  const [a, b] = octets
  return a === 127 || a === 10 || (a === 192 && b === 168) || (a === 172 && b >= 16 && b <= 31)
}

/** 本机回环（127.0.0.0/8、::1）或 RFC1918 私有网段。 */
export function isLocalOrPrivateHost(hostname: string): boolean {
  const host = hostname.replace(/^\[|\]$/g, '').toLowerCase()
  return host === '::1' || isPrivateIpv4(host)
}

/** 可用于一键导入的来源；不满足时返回空串。 */
export function pairOrigin(origin: string): string {
  let url: URL
  try {
    url = new URL(origin)
  } catch {
    return ''
  }
  if (url.protocol === 'https:') return url.origin
  if (url.protocol === 'http:' && isLocalOrPrivateHost(url.hostname)) return url.origin
  return ''
}

/** 当前来源是明文 HTTP（但已被 pairOrigin 放行）时需要向用户提示局域网明文风险。 */
export function isPlainHttpOrigin(origin: string): boolean {
  try {
    return new URL(origin).protocol === 'http:'
  } catch {
    return false
  }
}

FROM node:22-bookworm-slim AS base
WORKDIR /app

# Install dependencies
FROM base AS deps
COPY package.json package-lock.json* ./
RUN npm ci

# Build
FROM base AS build
COPY --from=deps /app/node_modules ./node_modules
COPY . .
ARG EGP_RELEASE_SHA
ARG NEXT_PUBLIC_EGP_API_BASE_URL
ARG NEXT_PUBLIC_SITE_URL
RUN node -e ' \
const sha = process.env.EGP_RELEASE_SHA || ""; \
if (sha !== "localdev" && !/^[0-9a-f]{40}$/.test(sha)) { \
  console.error("release revision must be localdev or an exact 40-character lowercase Git SHA"); \
  process.exit(1); \
} \
const allowLoopback = sha === "localdev"; \
const parseIpv4 = (s) => { \
  if (!/^(?:0|[1-9][0-9]{0,2})(?:\.(?:0|[1-9][0-9]{0,2})){3}$/.test(s)) return null; \
  const parts = s.split(".").map(Number); \
  return parts.every((n) => n >= 0 && n <= 255) ? parts : null; \
}; \
const parseIpv6 = (raw) => { \
  const s = raw.toLowerCase(); \
  if (!s || s.includes("%")) return null; \
  const halves = s.split("::"); \
  if (halves.length > 2) return null; \
  const parseSide = (side, allowV4Tail) => { \
    if (!side) return []; \
    const tokens = side.split(":"); \
    const out = []; \
    for (let i = 0; i < tokens.length; i += 1) { \
      const tok = tokens[i]; \
      if (allowV4Tail && i === tokens.length - 1 && tok.includes(".")) { \
        const v4 = parseIpv4(tok); \
        if (!v4) return null; \
        out.push((v4[0] << 8) | v4[1], (v4[2] << 8) | v4[3]); \
      } else if (/^[0-9a-f]{1,4}$/.test(tok)) { \
        out.push(parseInt(tok, 16)); \
      } else { \
        return null; \
      } \
    } \
    return out; \
  }; \
  const left = parseSide(halves[0], halves.length === 1); \
  const right = halves.length === 2 ? parseSide(halves[1], true) : []; \
  if (!left || !right) return null; \
  if (halves.length === 1) return left.length === 8 ? left : null; \
  const missing = 8 - (left.length + right.length); \
  if (missing < 1) return null; \
  return [...left, ...Array(missing).fill(0), ...right]; \
}; \
const validateUrl = (name, raw) => { \
  if (typeof raw !== "string" || !raw) throw new Error(`${name} must be set`); \
  if (/[\s\x00-\x1f\x7f-\x9f\ufeff\\]/.test(raw)) throw new Error(`${name} contains disallowed characters`); \
  const m = /^([A-Za-z][A-Za-z0-9+.-]*):\/\/([^/?#]*)(.*)$/.exec(raw); \
  if (!m) throw new Error(`${name} must be an absolute URL`); \
  const scheme = m[1].toLowerCase(); \
  const authority = m[2]; \
  if (!allowLoopback && scheme !== "https") throw new Error(`${name} must use https://`); \
  if (allowLoopback && scheme !== "http" && scheme !== "https") throw new Error(`${name} must use http:// or https://`); \
  if (!authority || authority.includes("@") || authority.includes("%")) throw new Error(`${name} has invalid authority`); \
  let host = ""; \
  let portStr; \
  let isIpv6 = false; \
  if (authority.startsWith("[")) { \
    const im = /^\[([^\]]+)\](?::([0-9]+))?$/.exec(authority); \
    if (!im) throw new Error(`${name} has invalid IPv6 authority`); \
    host = im[1].toLowerCase(); \
    portStr = im[2]; \
    isIpv6 = true; \
  } else { \
    if (authority.includes("[") || authority.includes("]")) throw new Error(`${name} has invalid host`); \
    const parts = authority.split(":"); \
    if (parts.length > 2) throw new Error(`${name} has invalid host:port`); \
    host = parts[0].toLowerCase(); \
    portStr = parts[1]; \
  } \
  if (portStr !== undefined) { \
    if (!/^[1-9][0-9]*$/.test(portStr)) throw new Error(`${name} has invalid port`); \
    const port = Number(portStr); \
    if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error(`${name} port out of range`); \
  } \
  if (isIpv6) { \
    const g = parseIpv6(host); \
    if (!g) throw new Error(`${name} has invalid IPv6 host`); \
    if (!allowLoopback) { \
      const isZero = g.every((x) => x === 0); \
      const isLoop = g.slice(0, 7).every((x) => x === 0) && g[7] === 1; \
      const isLinkLocal = (g[0] & 0xffc0) === 0xfe80; \
      const isV4Mapped = g.slice(0, 5).every((x) => x === 0) && g[5] === 0xffff; \
      let v4Bad = false; \
      if (isV4Mapped) { \
        const a = (g[6] >> 8) & 0xff; \
        const b = g[6] & 0xff; \
        const c = (g[7] >> 8) & 0xff; \
        const d = g[7] & 0xff; \
        v4Bad = a === 127 || (a === 0 && b === 0 && c === 0 && d === 0) || (a === 169 && b === 254); \
      } \
      if (isZero || isLoop || isLinkLocal || v4Bad) throw new Error(`${name} must not target loopback/unspecified/link-local`); \
    } \
  } else { \
    if (!host || host.startsWith(".") || host.includes("..")) throw new Error(`${name} has invalid hostname`); \
    const trimmed = host.endsWith(".") ? host.slice(0, -1) : host; \
    if (!trimmed || trimmed.length > 253) throw new Error(`${name} has invalid hostname length`); \
    if (trimmed === "localhost" || trimmed.endsWith(".localhost")) { \
      if (!allowLoopback) throw new Error(`${name} must not target localhost`); \
    } else { \
      const v4 = parseIpv4(host); \
      if (v4) { \
        if (!allowLoopback && (v4[0] === 127 || (v4[0] === 0 && v4[1] === 0 && v4[2] === 0 && v4[3] === 0) || (v4[0] === 169 && v4[1] === 254))) { \
          throw new Error(`${name} must not target loopback/unspecified/link-local IPv4`); \
        } \
      } else { \
        if (host.endsWith(".")) throw new Error(`${name} must not use trailing-dot host`); \
        const labels = trimmed.split("."); \
        if (!allowLoopback && labels.length < 2) throw new Error(`${name} must use a qualified hostname`); \
        for (const label of labels) { \
          if (!/^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label)) throw new Error(`${name} has invalid DNS label`); \
          if (label.startsWith("xn--")) { \
            const u = require("node:url"); \
            const decoded = u.domainToUnicode(label); \
            if (!decoded || decoded === label || decoded.startsWith("xn--")) throw new Error(`${name} has invalid punycode label`); \
            if (u.domainToASCII(decoded) !== label) throw new Error(`${name} has non-canonical punycode label`); \
            if (decoded.normalize("NFC") !== decoded) throw new Error(`${name} has non-NFC punycode label`); \
            if (decoded.normalize("NFKC") !== decoded) throw new Error(`${name} has non-NFKC punycode label`); \
            if (decoded.toLowerCase() !== decoded) throw new Error(`${name} has non-lowercase punycode label`); \
            const decodedChars = Array.from(decoded); \
            if (decodedChars[0] === "-" || decodedChars[decodedChars.length - 1] === "-" || (decodedChars[2] === "-" && decodedChars[3] === "-")) throw new Error(`${name} has invalid punycode hyphen placement`); \
            if (/^\p{M}/u.test(decoded) || !/^[\p{L}\p{M}\p{N}-]+$/u.test(decoded)) throw new Error(`${name} has disallowed punycode char`); \
          } \
        } \
        const tld = labels[labels.length - 1]; \
        if (!/^(?:[a-z]{2,}|xn--[a-z0-9]{2,})$/.test(tld)) throw new Error(`${name} has invalid TLD`); \
      } \
    } \
  } \
  new URL(raw); \
}; \
try { \
  validateUrl("NEXT_PUBLIC_EGP_API_BASE_URL", process.env.NEXT_PUBLIC_EGP_API_BASE_URL || ""); \
  validateUrl("NEXT_PUBLIC_SITE_URL", process.env.NEXT_PUBLIC_SITE_URL || ""); \
} catch (err) { \
  console.error(err instanceof Error ? err.message : String(err)); \
  process.exit(1); \
} \
'
ENV NEXT_TELEMETRY_DISABLED=1
ENV NEXT_PUBLIC_EGP_API_BASE_URL=${NEXT_PUBLIC_EGP_API_BASE_URL}
ENV NEXT_PUBLIC_SITE_URL=${NEXT_PUBLIC_SITE_URL}
RUN npm run build

# Runtime
FROM base AS runtime
ARG EGP_RELEASE_SHA
ARG NEXT_PUBLIC_EGP_API_BASE_URL
ARG NEXT_PUBLIC_SITE_URL
RUN case "$EGP_RELEASE_SHA" in \
      localdev) ;; \
      *) \
        release_sha_length="$(printf '%s' "$EGP_RELEASE_SHA" | wc -c)" && \
        release_sha_invalid="$(printf '%s' "$EGP_RELEASE_SHA" | LC_ALL=C tr -d '0123456789abcdef' | wc -c)" && \
        test "$release_sha_length" -eq 40 && \
        test "$release_sha_invalid" -eq 0 \
        ;; \
    esac || { echo "release revision must be localdev or an exact 40-character lowercase Git SHA" >&2; exit 1; }
LABEL org.opencontainers.image.revision="${EGP_RELEASE_SHA}" \
      com.egp.web.api_base_url="${NEXT_PUBLIC_EGP_API_BASE_URL}" \
      com.egp.web.site_url="${NEXT_PUBLIC_SITE_URL}"
ENV NODE_ENV=production
ENV NEXT_TELEMETRY_DISABLED=1
ENV EGP_RELEASE_SHA="${EGP_RELEASE_SHA}"

RUN addgroup --system --gid 1001 nodejs && \
    adduser --system --uid 1001 nextjs

COPY --from=build /app/public ./public
COPY --from=build --chown=nextjs:nodejs /app/.next/standalone ./
COPY --from=build --chown=nextjs:nodejs /app/.next/static ./.next/static

USER nextjs
EXPOSE 3000
ENV PORT=3000
ENV HOSTNAME="0.0.0.0"

CMD ["node", "server.js"]

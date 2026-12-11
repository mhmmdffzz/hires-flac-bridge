/**
 * Hi-Res FLAC Bridge - Cloudflare Worker
 *
 * Zero-dependency HTTP JSON audio addon server implementing:
 *   - GET /manifest.json
 *   - GET /search?q=<query>&quality=LOSSLESS
 *   - GET /stream/<trackId>?quality=LOSSLESS
 *   - GET /  (Status & live FLAC header verifier UI)
 *
 * Tiered quality priority:
 *   Tier 1: Genuine 24-bit Hi-Res FLAC (original uploads, verified binary `fLaC` header)
 *   Tier 2: Genuine 16-bit Lossless FLAC (original uploads, verified binary `fLaC` header)
 *   Fallback: Returns empty/404 when no genuine FLAC exists so the player falls back cleanly.
 */

export const APP_ID = "hires.flac.bridge";
export const APP_NAME = "Hi-Res FLAC Bridge";
export const APP_VERSION = "1.0.0";
const USER_AGENT = `HiRes-FLAC-Bridge/${APP_VERSION}`;

const IA_SEARCH_TIMEOUT_MS = 4500;
const IA_META_TIMEOUT_MS = 4000;
const IA_PROBE_TIMEOUT_MS = 9000;
const MAX_IA_ITEMS = 6;

const BRACKET_QUALITY_RE =
  /[\[\(][^\]\)]*(?:flac|24\s*-?bit|16\s*-?bit|96\s*khz|192\s*khz|48\s*khz|44\.1\s*khz|blu-?ray|hi-?res|lossless|sbd|aud|shn)[^\]\)]*[\]\)]/gi;
const LEADING_TRACK_NO_RE =
  /^\s*(?:d\d+t\d+|cd\d+[-_\s]*\d+|\d{1,3})\s*(?:[-._)\]]+\s*|\s+)/i;
const NON_ALNUM_RE = /[^a-z0-9]+/g;
const LUCENE_SPECIAL_RE = /([+\-&|!(){}\[\]^"~*?:\\/])/g;

// ---------------------------------------------------------------------------
// Genuine binary FLAC STREAMINFO parser (first 42 bytes)
// ---------------------------------------------------------------------------

/**
 * Parse and validate a genuine binary FLAC header (`fLaC` + STREAMINFO block).
 * @param {Uint8Array} bytes
 */
export function parseFlacStreamInfo(bytes) {
  if (!bytes || bytes.length < 42) return null;
  // Magic: 'f', 'L', 'a', 'C'
  if (bytes[0] !== 0x66 || bytes[1] !== 0x4c || bytes[2] !== 0x61 || bytes[3] !== 0x43) {
    return null;
  }
  const blockType = bytes[4] & 0x7f;
  const blockLen = (bytes[5] << 16) | (bytes[6] << 8) | bytes[7];
  if (blockType !== 0 || blockLen < 34) return null;

  const view = new DataView(bytes.buffer, bytes.byteOffset + 8, 34);
  // Bytes 10..18 of STREAMINFO:
  // 20 bits sampleRate | 3 bits (channels-1) | 5 bits (bitDepth-1) | 36 bits totalSamples
  const packed = view.getBigUint64(10, false);
  const sampleRate = Number((packed >> 44n) & 0xfffffn);
  const channels = Number(((packed >> 41n) & 0x7n) + 1n);
  const bitDepth = Number(((packed >> 36n) & 0x1fn) + 1n);
  const totalSamples = Number(packed & 0xfffffffffn);

  if (sampleRate === 0 || channels === 0 || bitDepth < 4) return null;
  const durationSecs = totalSamples > 0 ? totalSamples / sampleRate : 0;
  const isHiRes = sampleRate > 48000 || bitDepth > 16;

  let qualityLabel;
  if (isHiRes) {
    const khz = sampleRate % 1000 === 0 ? `${sampleRate / 1000}` : (sampleRate / 1000).toFixed(1);
    qualityLabel = `Hi-Res Lossless ${bitDepth}-bit ${khz} kHz FLAC`;
  } else {
    qualityLabel = `Lossless ${bitDepth}-bit FLAC`;
  }

  return {
    sampleRate,
    channels,
    bitDepth,
    totalSamples,
    durationSecs,
    isHiRes,
    qualityLabel,
  };
}

// ---------------------------------------------------------------------------
// Normalization, title cleanup & ID encoding
// ---------------------------------------------------------------------------

export function normText(s) {
  return String(s || "")
    .toLowerCase()
    .replace(NON_ALNUM_RE, " ")
    .trim();
}

export function tokens(s) {
  const n = normText(s);
  return n ? n.split(" ") : [];
}

export function cleanTrackTitle(rawTitle, artist, album) {
  let t = String(rawTitle || "").trim();
  if (t.toLowerCase().endsWith(".flac")) {
    t = t.slice(0, -5);
  }
  t = t.replace(BRACKET_QUALITY_RE, " ");
  const parts = t
    .split(/\s+-\s+/)
    .map((p) => p.trim())
    .filter(Boolean);
  if (parts.length >= 2) {
    const artistNorm = normText(artist);
    const albumNorm = normText(album);
    const filtered = parts.filter((part, idx) => {
      const pn = normText(part);
      if (idx < parts.length - 1 && artistNorm && (pn === artistNorm || artistNorm.includes(pn))) {
        return false;
      }
      if (idx < parts.length - 1 && albumNorm && (pn === albumNorm || albumNorm.includes(pn))) {
        return false;
      }
      return true;
    });
    if (filtered.length > 0) {
      t = filtered.join(" - ");
    }
  }
  t = t.replace(LEADING_TRACK_NO_RE, "").replace(/^[\s\-_.]+|[\s\-_.]+$/g, "");
  t = t.replace(/\s+/g, " ").trim();
  return t || String(rawTitle || "").trim();
}

export function parseDurationSecs(raw) {
  if (raw == null) return null;
  if (typeof raw === "number") return raw > 0 ? Math.round(raw) : null;
  const text = String(raw).trim();
  if (!text) return null;
  if (text.includes(":")) {
    const nums = text.split(":").map(Number);
    if (nums.some(Number.isNaN)) return null;
    if (nums.length === 2) return Math.round(nums[0] * 60 + nums[1]);
    if (nums.length === 3) return Math.round(nums[0] * 3600 + nums[1] * 60 + nums[2]);
    return null;
  }
  const n = Number(text);
  return Number.isFinite(n) && n > 0 ? Math.round(n) : null;
}

function firstStr(val) {
  if (typeof val === "string") return val.trim();
  if (Array.isArray(val)) {
    for (const item of val) {
      if (typeof item === "string" && item.trim()) return item.trim();
    }
  }
  return "";
}

function bytesToBase64Url(bytes) {
  let bin = "";
  for (let i = 0; i < bytes.length; i++) {
    bin += String.fromCharCode(bytes[i]);
  }
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function base64UrlToBytes(b64url) {
  const b64 = b64url.replace(/-/g, "+").replace(/_/g, "/");
  const pad = "=".repeat((4 - (b64.length % 4)) % 4);
  const bin = atob(b64 + pad);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) {
    out[i] = bin.charCodeAt(i);
  }
  return out;
}

export function encodeTrackId(identifier, filename) {
  const payload = new TextEncoder().encode(JSON.stringify([identifier, filename]));
  return "ia_" + bytesToBase64Url(payload);
}

export function decodeTrackId(trackId) {
  if (!trackId || !trackId.startsWith("ia_")) return null;
  try {
    const raw = new TextDecoder().decode(base64UrlToBytes(trackId.slice(3)));
    const arr = JSON.parse(raw);
    if (Array.isArray(arr) && arr.length === 2 && typeof arr[0] === "string" && typeof arr[1] === "string") {
      return [arr[0], arr[1]];
    }
  } catch {
    return null;
  }
  return null;
}

// ---------------------------------------------------------------------------
// Internet Archive tiered FLAC search & stream verification
// ---------------------------------------------------------------------------

async function fetchJson(url, timeoutMs, fetchImpl = fetch) {
  const res = await fetchImpl(url, {
    headers: {
      "User-Agent": USER_AGENT,
      Accept: "application/json",
    },
    signal: AbortSignal.timeout(timeoutMs),
    cf: { cacheTtl: 900, cacheEverything: true },
  });
  if (!res.ok) return null;
  return res.json();
}

async function queryArchive(lucene, rows, fetchImpl = fetch) {
  const params = new URLSearchParams();
  params.set("q", lucene);
  params.append("fl[]", "identifier");
  params.append("fl[]", "title");
  params.append("fl[]", "creator");
  params.append("fl[]", "downloads");
  params.append("sort[]", "downloads desc");
  params.set("rows", String(rows));
  params.set("output", "json");
  try {
    const data = await fetchJson(
      `https://archive.org/advancedsearch.php?${params.toString()}`,
      IA_SEARCH_TIMEOUT_MS,
      fetchImpl,
    );
    return data?.response?.docs || [];
  } catch {
    return [];
  }
}

/**
 * Rank candidate FLAC files with strict tiered priority:
 *   1. Title token overlap
 *   2. Tier 1 (24-bit Hi-Res FLAC) strictly ahead of Tier 2 (16-bit Lossless FLAC)
 *   3. Overall metadata/artist token overlap
 *   4. Full-length track (>= 20s)
 */
export function rankCandidates(candidates) {
  return [...candidates].sort((a, b) => {
    for (let i = 0; i < a.rank.length; i++) {
      if (b.rank[i] !== a.rank[i]) return b.rank[i] - a.rank[i];
    }
    return 0;
  });
}

export async function searchFlacTracks(query, fetchImpl = fetch) {
  const words = tokens(query).slice(0, 8);
  if (words.length === 0) return [];

  const esc = (w) => w.replace(LUCENE_SPECIAL_RE, "\\$1");
  const safeAnd = words.map(esc).join(" AND ");

  const buildLucene = (fmt, terms) =>
    `mediatype:(audio OR etree) AND format:"${fmt}" AND NOT access-restricted-item:true AND (${terms})`;

  // Tiered parallel search: 24-bit Hi-Res + 16-bit Lossless simultaneously
  let [docs24, docs16] = await Promise.all([
    queryArchive(buildLucene("24bit Flac", safeAnd), 4, fetchImpl),
    queryArchive(buildLucene("Flac", safeAnd), 4, fetchImpl),
  ]);

  if (docs24.length === 0 && docs16.length === 0 && words.length > 2) {
    const safeOr = words.map(esc).join(" ");
    [docs24, docs16] = await Promise.all([
      queryArchive(buildLucene("24bit Flac", safeOr), 4, fetchImpl),
      queryArchive(buildLucene("Flac", safeOr), 4, fetchImpl),
    ]);
  }

  const ids = [];
  const seenIds = new Set();
  for (const doc of [...docs24, ...docs16]) {
    const ident = String(doc?.identifier || "").trim();
    if (ident && !seenIds.has(ident)) {
      seenIds.add(ident);
      ids.push(ident);
      if (ids.length >= MAX_IA_ITEMS) break;
    }
  }
  if (ids.length === 0) return [];

  const settled = await Promise.allSettled(
    ids.map(async (ident) => {
      const meta = await fetchJson(
        `https://archive.org/metadata/${encodeURIComponent(ident)}`,
        IA_META_TIMEOUT_MS,
        fetchImpl,
      );
      return meta ? [ident, meta] : null;
    }),
  );

  const qSet = new Set(words);
  const candidates = [];

  for (const outcome of settled) {
    if (outcome.status !== "fulfilled" || !outcome.value) continue;
    const [ident, meta] = outcome.value;
    const itemMeta = meta?.metadata || {};
    if (String(itemMeta["access-restricted-item"] || "").toLowerCase() === "true") continue;

    const itemCreator = firstStr(itemMeta.creator) || firstStr(itemMeta.artist);
    const itemTitle = firstStr(itemMeta.title) || ident;

    for (const f of meta?.files || []) {
      const fname = String(f?.name || "");
      if (!fname.toLowerCase().endsWith(".flac")) continue;
      // STRICT: only original uploaded FLAC files (never derived/transcoded)
      if (String(f?.source || "").toLowerCase() !== "original") continue;
      if (String(f?.private || "").toLowerCase() === "true") continue;

      const fmtLabel = String(f?.format || "Flac");
      const is24 =
        fmtLabel.toLowerCase().includes("24") ||
        fname.toLowerCase().includes("24bit") ||
        itemTitle.toLowerCase().includes("24-bit");

      const baseStem = fname.split("/").pop()?.replace(/\.flac$/i, "") || fname;
      const rawTitle = firstStr(f?.title) || baseStem;
      const fileArtist = firstStr(f?.creator) || firstStr(f?.artist) || itemCreator;
      const fileAlbum = firstStr(f?.album) || itemTitle;
      const cleanedTitle = cleanTrackTitle(rawTitle, fileArtist, fileAlbum);
      const duration = parseDurationSecs(f?.length);

      const hay = new Set(tokens(`${cleanedTitle} ${rawTitle} ${fileArtist} ${itemTitle}`));
      let overlap = 0;
      for (const w of qSet) if (hay.has(w)) overlap++;

      const titleSet = new Set(tokens(cleanedTitle));
      let titleOverlap = 0;
      for (const w of qSet) if (titleSet.has(w)) titleOverlap++;

      candidates.push({
        rank: [titleOverlap, is24 ? 1 : 0, overlap, duration && duration >= 20 ? 1 : 0],
        track: {
          id: encodeTrackId(ident, fname),
          title: cleanedTitle,
          artist: fileArtist || "Internet Archive",
          duration,
          audioQuality: is24 ? "Hi-Res Lossless 24-bit FLAC" : "Lossless 16-bit FLAC",
          format: "FLAC",
          provider: "Internet Archive",
          tier: is24 ? "Tier 1 · 24-bit Hi-Res" : "Tier 2 · 16-bit Lossless",
        },
      });
    }
  }

  const ranked = rankCandidates(candidates);
  const seenTrackIds = new Set();
  const tracks = [];
  for (const entry of ranked) {
    if (seenTrackIds.has(entry.track.id)) continue;
    seenTrackIds.add(entry.track.id);
    tracks.push(entry.track);
    if (tracks.length >= 40) break;
  }
  return tracks;
}

export async function resolveFlacStream(identifier, filename, fetchImpl = fetch) {
  const encodedFile = filename
    .split("/")
    .map((seg) => encodeURIComponent(seg))
    .join("/");
  const downloadUrl = `https://archive.org/download/${encodeURIComponent(identifier)}/${encodedFile}`;

  let res;
  try {
    res = await fetchImpl(downloadUrl, {
      headers: {
        "User-Agent": USER_AGENT,
        Range: "bytes=0-41",
        "Accept-Encoding": "identity",
      },
      redirect: "follow",
      signal: AbortSignal.timeout(IA_PROBE_TIMEOUT_MS),
    });
  } catch {
    return null;
  }

  if (!res.ok && res.status !== 206) return null;
  const buf = new Uint8Array(await res.arrayBuffer());
  const specs = parseFlacStreamInfo(buf.subarray(0, 42));
  if (!specs) return null;

  let totalSize = 0;
  const contentRange = res.headers.get("content-range") || "";
  if (contentRange.includes("/")) {
    const tail = contentRange.split("/").pop()?.trim() || "";
    if (/^\d+$/.test(tail)) totalSize = Number(tail);
  }
  if (totalSize === 0) {
    const cl = res.headers.get("content-length") || "";
    if (/^\d+$/.test(cl) && Number(cl) > 42) {
      totalSize = Number(cl);
    }
  }

  const bitrateKbps =
    totalSize > 0 && specs.durationSecs > 0
      ? Math.floor((totalSize * 8) / specs.durationSecs / 1000)
      : null;

  return {
    url: res.url || downloadUrl,
    format: "FLAC",
    codec: "FLAC",
    container: "FLAC",
    mimeType: "audio/flac",
    quality: specs.qualityLabel,
    sampleRate: specs.sampleRate,
    bitDepth: specs.bitDepth,
    channels: specs.channels,
    bitrate: bitrateKbps,
    fileSize: totalSize > 0 ? totalSize : null,
    duration: specs.durationSecs > 0 ? Number(specs.durationSecs.toFixed(2)) : null,
    encrypted: false,
    verifiedFlac: true,
    tier: specs.isHiRes ? "Tier 1 · 24-bit Hi-Res" : "Tier 2 · 16-bit Lossless",
  };
}

// ---------------------------------------------------------------------------
// HTTP Response helpers & status page
// ---------------------------------------------------------------------------

function jsonResponse(obj, status = 200, cacheSecs = 0) {
  const headers = {
    "Content-Type": "application/json; charset=utf-8",
    "Access-Control-Allow-Origin": "*",
  };
  if (cacheSecs > 0) {
    headers["Cache-Control"] = `public, max-age=${cacheSecs}`;
  }
  return new Response(JSON.stringify(obj), { status, headers });
}

function statusPageHtml(origin) {
  const safeOrigin = origin.replace(/[<>"'&]/g, "");
  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>${APP_NAME}</title>
<style>
  body { font-family: system-ui, -apple-system, sans-serif; background: #0f1115; color: #eef2f7; margin: 0; padding: 32px 20px; }
  .wrap { max-width: 780px; margin: 0 auto; }
  .card { background: #171b22; border: 1px solid #262c38; border-radius: 14px; padding: 20px 22px; margin-bottom: 16px; }
  h1 { margin: 0 0 6px; font-size: 22px; }
  .muted { color: #9aa4b2; font-size: 14px; }
  code { background: #0b0d11; padding: 3px 8px; border-radius: 6px; color: #7dd3fc; }
  .row { display: flex; gap: 10px; margin-top: 12px; }
  input { flex: 1; padding: 10px 12px; border-radius: 8px; border: 1px solid #303848; background: #0b0d11; color: #fff; font-size: 14px; }
  button { padding: 10px 16px; border-radius: 8px; border: 0; background: #38bdf8; color: #081018; font-weight: 600; cursor: pointer; }
  .item { padding: 12px 0; border-top: 1px solid #232936; display: flex; justify-content: space-between; align-items: center; gap: 12px; }
  .ok { color: #4ade80; font-size: 13px; margin-top: 4px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>${APP_NAME} v${APP_VERSION}</h1>
    <p class="muted">Hi-Res FLAC addon server is online. Paste this URL in your player's Hi-Res audio source settings:</p>
    <p><code>${safeOrigin}</code></p>
    <p class="muted">Tiered priority: <b>Tier 1 (24-bit Hi-Res FLAC)</b> &rarr; <b>Tier 2 (16-bit Lossless FLAC)</b> &rarr; automatic player fallback. Every stream is verified against the binary <code>fLaC</code> STREAMINFO header.</p>
  </div>
  <div class="card">
    <b>Live FLAC Search &amp; Binary Header Verifier</b>
    <div class="row">
      <input id="q" value="Nine Inch Nails Ghosts" placeholder="Search tracks..." />
      <button onclick="runSearch()">Search FLAC</button>
    </div>
    <div id="out" style="margin-top:14px" class="muted">Click "Search FLAC" and verify any track's 42-byte binary fLaC header.</div>
  </div>
</div>
<script>
async function runSearch() {
  const q = document.getElementById('q').value.trim();
  const out = document.getElementById('out');
  out.textContent = 'Searching genuine FLAC uploads...';
  const r = await fetch('/search?q=' + encodeURIComponent(q) + '&quality=LOSSLESS');
  const data = await r.json();
  if (!data.tracks || !data.tracks.length) { out.textContent = 'No genuine original FLAC found for this query.'; return; }
  out.innerHTML = data.tracks.slice(0, 15).map((t, i) => \`
    <div class="item">
      <div>
        <div><b>\${t.title}</b> - \${t.artist}</div>
        <div class="muted">\${t.tier || t.audioQuality} · \${t.duration ? t.duration + 's' : '?'} · \${t.provider}</div>
        <div id="v_\${i}"></div>
      </div>
      <button onclick="verify('\${t.id}', \${i})">Verify fLaC</button>
    </div>\`).join('');
}
async function verify(id, idx) {
  const el = document.getElementById('v_' + idx);
  el.textContent = 'Probing 42-byte fLaC STREAMINFO header...';
  const r = await fetch('/stream/' + encodeURIComponent(id) + '?quality=LOSSLESS');
  const d = await r.json();
  if (!r.ok) { el.textContent = 'Failed: ' + (d.error || r.status); return; }
  el.innerHTML = \`<div class="ok">Verified fLaC: \${d.codec} · \${d.bitDepth}-bit · \${(d.sampleRate/1000).toFixed(1)} kHz · \${d.bitrate || '?'} kbps · \${d.fileSize ? (d.fileSize/1048576).toFixed(1) + ' MB' : '?'}</div>\`;
}
</script>
</body>
</html>`;
}

// ---------------------------------------------------------------------------
// Cloudflare Worker fetch entrypoint
// ---------------------------------------------------------------------------

export default {
  async fetch(request) {
    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
          "Access-Control-Allow-Headers": "*",
        },
      });
    }

    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, "") || "/";

    if (request.method === "HEAD") {
      return new Response(null, { status: 200 });
    }

    if (path === "/") {
      return new Response(statusPageHtml(url.origin), {
        status: 200,
        headers: { "Content-Type": "text/html; charset=utf-8" },
      });
    }

    if (path === "/manifest.json") {
      return jsonResponse(
        {
          id: APP_ID,
          name: APP_NAME,
          version: APP_VERSION,
          description:
            "Tiered Hi-Res FLAC addon server (24-bit Hi-Res FLAC -> 16-bit Lossless FLAC) with binary fLaC STREAMINFO verification.",
          resources: ["search", "stream"],
          settings: [
            {
              key: "quality",
              default: "LOSSLESS",
              options: [
                { label: "Hi-Res Lossless (24-bit FLAC)", value: "LOSSLESS" },
                { label: "Lossless (16-bit FLAC)", value: "FLAC" },
              ],
            },
          ],
        },
        200,
        3600,
      );
    }

    if (path === "/search") {
      const q = (url.searchParams.get("q") || "").trim();
      if (!q) return jsonResponse({ tracks: [] }, 200);
      const tracks = await searchFlacTracks(q);
      return jsonResponse({ tracks }, 200, 300);
    }

    if (path.startsWith("/stream/")) {
      const trackId = decodeURIComponent(path.slice("/stream/".length)).trim();
      const decoded = decodeTrackId(trackId);
      if (!decoded) {
        return jsonResponse({ error: "invalid track id" }, 404);
      }
      const [ident, fname] = decoded;
      const stream = await resolveFlacStream(ident, fname);
      if (!stream) {
        return jsonResponse({ error: "not found or not a verified FLAC stream" }, 404);
      }
      return jsonResponse(stream, 200, 300);
    }

    return jsonResponse({ error: "not found" }, 404);
  },
};

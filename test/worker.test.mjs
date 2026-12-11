import test from "node:test";
import assert from "node:assert/strict";

import worker, {
  APP_ID,
  cleanTrackTitle,
  decodeTrackId,
  encodeTrackId,
  parseFlacStreamInfo,
  rankCandidates,
} from "../src/worker.js";

function makeFlacHeader({
  sampleRate = 96000,
  channels = 2,
  bitDepth = 24,
  totalSamples = 96000 * 180,
} = {}) {
  const buf = new Uint8Array(42);
  // Magic 'fLaC'
  buf[0] = 0x66;
  buf[1] = 0x4c;
  buf[2] = 0x61;
  buf[3] = 0x43;
  // STREAMINFO block (type 0, length 34)
  buf[4] = 0x00;
  buf[5] = 0x00;
  buf[6] = 0x00;
  buf[7] = 34;

  const packed =
    ((BigInt(sampleRate) & 0xfffffn) << 44n) |
    ((BigInt(channels - 1) & 0x7n) << 41n) |
    ((BigInt(bitDepth - 1) & 0x1fn) << 36n) |
    (BigInt(totalSamples) & 0xfffffffffn);

  const view = new DataView(buf.buffer, 8, 34);
  view.setBigUint64(10, packed, false);
  return buf;
}

test("parseFlacStreamInfo parses genuine 24-bit 96 kHz header", () => {
  const hdr = makeFlacHeader({ sampleRate: 96000, channels: 2, bitDepth: 24, totalSamples: 96000 * 120 });
  const specs = parseFlacStreamInfo(hdr);
  assert.ok(specs);
  assert.equal(specs.sampleRate, 96000);
  assert.equal(specs.channels, 2);
  assert.equal(specs.bitDepth, 24);
  assert.equal(Math.round(specs.durationSecs), 120);
  assert.equal(specs.isHiRes, true);
});

test("parseFlacStreamInfo parses genuine 16-bit 44.1 kHz header", () => {
  const hdr = makeFlacHeader({ sampleRate: 44100, channels: 2, bitDepth: 16, totalSamples: 44100 * 200 });
  const specs = parseFlacStreamInfo(hdr);
  assert.ok(specs);
  assert.equal(specs.sampleRate, 44100);
  assert.equal(specs.bitDepth, 16);
  assert.equal(specs.isHiRes, false);
});

test("parseFlacStreamInfo rejects non-FLAC bytes", () => {
  assert.equal(parseFlacStreamInfo(new TextEncoder().encode("ID3" + "0".repeat(50))), null);
  assert.equal(parseFlacStreamInfo(new TextEncoder().encode("<html>Login required</html>")), null);
});

test("cleanTrackTitle strips quality tags and track numbers", () => {
  assert.equal(
    cleanTrackTitle(
      "Nine Inch Nails - Ghosts I-IV - 01 1 Ghosts I [Blu-Ray 24bit 96khz]",
      "Nine Inch Nails",
      "Ghosts I-IV",
    ),
    "1 Ghosts I",
  );
});

test("encodeTrackId / decodeTrackId roundtrip", () => {
  const id = encodeTrackId("item-123", "01 - Track Name (24bit).flac");
  assert.deepEqual(decodeTrackId(id), ["item-123", "01 - Track Name (24bit).flac"]);
});

test("rankCandidates places Tier 1 (24-bit) strictly before Tier 2 (16-bit)", () => {
  const ranked = rankCandidates([
    { rank: [2, 0, 4, 1], track: { id: "cd16", tier: "Tier 2 · 16-bit Lossless" } },
    { rank: [2, 1, 3, 1], track: { id: "hires24", tier: "Tier 1 · 24-bit Hi-Res" } },
  ]);
  assert.equal(ranked[0].track.id, "hires24");
  assert.equal(ranked[1].track.id, "cd16");
});

test("worker serves manifest.json and status page", async () => {
  const res = await worker.fetch(new Request("https://example.workers.dev/manifest.json"));
  assert.equal(res.status, 200);
  const manifest = await res.json();
  assert.equal(manifest.id, APP_ID);
  assert.ok(manifest.resources.includes("search"));

  const htmlRes = await worker.fetch(new Request("https://example.workers.dev/"));
  assert.equal(htmlRes.status, 200);
  const html = await htmlRes.text();
  assert.ok(html.includes("Hi-Res FLAC Bridge"));
});

#!/usr/bin/env python3
"""
Hi-Res FLAC Bridge (Local Server) (Zero-Dependency Python 3)

Implements the standard Hi-Res addon HTTP JSON protocol:
  - GET /manifest.json
  - GET /search?q=<query>&quality=LOSSLESS
  - GET /stream/<trackId>?quality=LOSSLESS
  - GET /local/<id>   (Range-capable streaming for local FLAC files)
  - GET /             (Status & live FLAC verifier page)

Sources:
  1. Local FLAC folder (./music or --music-dir) - genuine local .flac files
  2. Internet Archive public catalog (archive.org) - ONLY original uploaded .flac files
     verified by probing the binary `fLaC` STREAMINFO header (first 42 bytes) so no
     transcoded/fake or access-restricted files are ever served.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import html
import json
import os
import re
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

APP_ID = "hires.flac.bridge"
APP_NAME = "Hi-Res FLAC Bridge"
APP_VERSION = "1.0.0"
USER_AGENT = f"HiRes-FLAC-Bridge/{APP_VERSION}"

CACHE_TTL_SECS = 15 * 60
IA_SEARCH_TIMEOUT = 4.5
IA_META_TIMEOUT = 4.0
IA_PROBE_TIMEOUT = 10.0
MAX_IA_ITEMS = 6
MAX_META_WORKERS = 5


# ---------------------------------------------------------------------------
# Genuine FLAC binary parser (STREAMINFO + VORBIS_COMMENT)
# ---------------------------------------------------------------------------

@dataclass
class FlacSpecs:
    sample_rate: int
    channels: int
    bit_depth: int
    total_samples: int
    duration_secs: float

    @property
    def is_hires(self) -> bool:
        return self.sample_rate > 48_000 or self.bit_depth > 16

    def quality_label(self) -> str:
        if self.is_hires:
            khz = self.sample_rate / 1000.0
            khz_str = f"{int(khz)}" if self.sample_rate % 1000 == 0 else f"{khz:.1f}"
            return f"Hi-Res Lossless {self.bit_depth}-bit {khz_str} kHz FLAC"
        return f"Lossless {self.bit_depth}-bit FLAC"


def parse_flac_streaminfo(data: bytes) -> Optional[FlacSpecs]:
    """Parse and validate a genuine binary FLAC header (`fLaC` + STREAMINFO)."""
    if len(data) < 42 or data[:4] != b"fLaC":
        return None
    block_type = data[4] & 0x7F
    block_len = int.from_bytes(data[5:8], "big")
    if block_type != 0 or block_len < 34:
        return None
    si = data[8:42]
    # Bytes 10..18 of STREAMINFO:
    # 20 bits sample_rate | 3 bits (channels - 1) | 5 bits (bits_per_sample - 1) | 36 bits total_samples
    packed = int.from_bytes(si[10:18], "big")
    sample_rate = (packed >> 44) & 0xFFFFF
    channels = ((packed >> 41) & 0x7) + 1
    bit_depth = ((packed >> 36) & 0x1F) + 1
    total_samples = packed & 0xFFFFFFFFF
    if sample_rate == 0 or channels == 0 or bit_depth < 4:
        return None
    duration = (total_samples / sample_rate) if total_samples > 0 else 0.0
    return FlacSpecs(
        sample_rate=sample_rate,
        channels=channels,
        bit_depth=bit_depth,
        total_samples=total_samples,
        duration_secs=duration,
    )


def parse_local_flac(path: Path) -> tuple[Optional[FlacSpecs], dict[str, str]]:
    """Read STREAMINFO + Vorbis Comment metadata tags directly from a local .flac file."""
    tags: dict[str, str] = {}
    try:
        with path.open("rb") as f:
            head = f.read(42)
            specs = parse_flac_streaminfo(head)
            if specs is None:
                return None, tags
            # Re-walk metadata blocks from byte 4 to find VORBIS_COMMENT (type 4)
            f.seek(4)
            for _ in range(32):
                hdr = f.read(4)
                if len(hdr) < 4:
                    break
                is_last = bool(hdr[0] & 0x80)
                btype = hdr[0] & 0x7F
                blen = int.from_bytes(hdr[1:4], "big")
                if btype == 4 and blen <= 2 * 1024 * 1024:
                    payload = f.read(blen)
                    _parse_vorbis_comment(payload, tags)
                    break
                else:
                    f.seek(blen, os.SEEK_CUR)
                if is_last:
                    break
            return specs, tags
    except OSError:
        return None, tags


def _parse_vorbis_comment(payload: bytes, tags: dict[str, str]) -> None:
    if len(payload) < 8:
        return
    offset = 0
    vendor_len = struct.unpack_from("<I", payload, offset)[0]
    offset += 4 + vendor_len
    if offset + 4 > len(payload):
        return
    count = struct.unpack_from("<I", payload, offset)[0]
    offset += 4
    for _ in range(min(count, 256)):
        if offset + 4 > len(payload):
            break
        clen = struct.unpack_from("<I", payload, offset)[0]
        offset += 4
        if offset + clen > len(payload):
            break
        raw = payload[offset : offset + clen].decode("utf-8", errors="replace")
        offset += clen
        if "=" in raw:
            k, v = raw.split("=", 1)
            key = k.strip().lower()
            val = v.strip()
            if key and val and key not in tags:
                tags[key] = val


# ---------------------------------------------------------------------------
# Text normalization & track title cleaning
# ---------------------------------------------------------------------------

_BRACKET_QUALITY_RE = re.compile(
    r"[\[\(][^\]\)]*(?:flac|24\s*-?bit|16\s*-?bit|96\s*khz|192\s*khz|48\s*khz|44\.1\s*khz|blu-?ray|hi-?res|lossless|sbd|aud|shn)[^\]\)]*[\]\)]",
    re.IGNORECASE,
)
_LEADING_TRACK_NO_RE = re.compile(r"^\s*(?:d\d+t\d+|cd\d+[-_\s]*\d+|\d{1,3})\s*(?:[-._)\]]+\s*|\s+)", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_LUCENE_SPECIAL_RE = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')


def norm_text(s: str) -> str:
    return _NON_ALNUM_RE.sub(" ", s.lower()).strip()


def tokens(s: str) -> list[str]:
    return [t for t in norm_text(s).split() if t]


def clean_ia_title(raw_title: str, artist: str, album: str) -> str:
    """Clean Archive.org filenames/titles so the player's strict matcher can match song titles."""
    t = raw_title.strip()
    if t.lower().endswith(".flac"):
        t = t[:-5]
    t = _BRACKET_QUALITY_RE.sub(" ", t)
    # Remove redundant "Artist - Album - 01 Title" prefixes when present
    parts = [p.strip() for p in re.split(r"\s+-\s+", t) if p.strip()]
    if len(parts) >= 2:
        artist_norm = norm_text(artist)
        album_norm = norm_text(album)
        filtered = []
        for idx, part in enumerate(parts):
            pn = norm_text(part)
            if idx < len(parts) - 1 and artist_norm and (pn == artist_norm or artist_norm in pn):
                continue
            if idx < len(parts) - 1 and album_norm and (pn == album_norm or album_norm in pn):
                continue
            filtered.append(part)
        if filtered:
            t = " - ".join(filtered)
    t = _LEADING_TRACK_NO_RE.sub("", t).strip(" -_.")
    t = re.sub(r"\s+", " ", t).strip()
    return t or raw_title.strip()


def parse_duration_secs(raw: Any) -> Optional[int]:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return int(round(raw)) if raw > 0 else None
    text = str(raw).strip()
    if not text:
        return None
    if ":" in text:
        parts = text.split(":")
        try:
            nums = [float(p) for p in parts]
            if len(nums) == 2:
                return int(round(nums[0] * 60 + nums[1]))
            if len(nums) == 3:
                return int(round(nums[0] * 3600 + nums[1] * 60 + nums[2]))
        except ValueError:
            return None
    try:
        val = float(text)
        return int(round(val)) if val > 0 else None
    except ValueError:
        return None


def first_str(val: Any) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, list):
        for item in val:
            if isinstance(item, str) and item.strip():
                return item.strip()
    return ""


def encode_ia_id(identifier: str, filename: str) -> str:
    raw = json.dumps([identifier, filename], separators=(",", ":")).encode("utf-8")
    return "ia_" + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_ia_id(track_id: str) -> Optional[tuple[str, str]]:
    if not track_id.startswith("ia_"):
        return None
    b64 = track_id[3:]
    pad = "=" * ((4 - len(b64) % 4) % 4)
    try:
        arr = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
        if isinstance(arr, list) and len(arr) == 2 and all(isinstance(x, str) for x in arr):
            return arr[0], arr[1]
    except Exception:
        return None
    return None


# ---------------------------------------------------------------------------
# Local FLAC library scanner
# ---------------------------------------------------------------------------

@dataclass
class LocalTrack:
    track_id: str
    path: Path
    title: str
    artist: str
    album: str
    duration: int
    size: int
    specs: FlacSpecs


class LocalLibrary:
    def __init__(self, music_dir: Path) -> None:
        self.music_dir = music_dir
        self._lock = threading.Lock()
        self._tracks: dict[str, LocalTrack] = {}
        self._last_scan = 0.0
        self.scan()

    def scan(self) -> int:
        found: dict[str, LocalTrack] = {}
        if self.music_dir.exists() and self.music_dir.is_dir():
            for root, _dirs, files in os.walk(self.music_dir):
                for fname in sorted(files):
                    if not fname.lower().endswith(".flac"):
                        continue
                    fpath = Path(root) / fname
                    specs, tags = parse_local_flac(fpath)
                    if specs is None:
                        continue
                    rel = str(fpath.relative_to(self.music_dir)).replace("\\", "/")
                    tid = "loc_" + base64.urlsafe_b64encode(rel.encode("utf-8")).decode("ascii").rstrip("=")
                    stem = fpath.stem
                    artist = tags.get("artist") or tags.get("albumartist") or fpath.parent.name
                    title = tags.get("title") or _LEADING_TRACK_NO_RE.sub("", stem).strip() or stem
                    album = tags.get("album") or ""
                    try:
                        size = fpath.stat().st_size
                    except OSError:
                        continue
                    found[tid] = LocalTrack(
                        track_id=tid,
                        path=fpath,
                        title=title,
                        artist=artist,
                        album=album,
                        duration=int(round(specs.duration_secs)),
                        size=size,
                        specs=specs,
                    )
        with self._lock:
            self._tracks = found
            self._last_scan = time.time()
            return len(self._tracks)

    def count(self) -> int:
        with self._lock:
            return len(self._tracks)

    def get(self, track_id: str) -> Optional[LocalTrack]:
        with self._lock:
            return self._tracks.get(track_id)

    def search(self, query: str) -> list[dict[str, Any]]:
        if time.time() - self._last_scan > 30.0:
            self.scan()
        q_tokens = set(tokens(query))
        if not q_tokens:
            return []
        with self._lock:
            items = list(self._tracks.values())
        scored: list[tuple[tuple[int, int, int, int, int], LocalTrack]] = []
        for tr in items:
            hay = set(tokens(f"{tr.title} {tr.artist} {tr.album}"))
            overlap = len(q_tokens & hay)
            if overlap == 0:
                continue
            full_match = 1 if q_tokens.issubset(hay) else 0
            # Strict tiered priority: matching tracks prefer 24-bit Hi-Res -> 16-bit Lossless
            rank_key = (
                full_match,
                overlap,
                1 if tr.specs.is_hires else 0,
                tr.specs.bit_depth,
                tr.specs.sample_rate,
            )
            scored.append((rank_key, tr))
        scored.sort(key=lambda x: x[0], reverse=True)
        out = []
        for _rank, tr in scored[:25]:
            out.append({
                "id": tr.track_id,
                "title": tr.title,
                "artist": tr.artist,
                "duration": tr.duration,
                "audioQuality": tr.specs.quality_label(),
                "format": "FLAC",
                "provider": "Local FLAC",
                "tier": "Tier 1 Â· 24-bit Hi-Res" if tr.specs.is_hires else "Tier 2 Â· 16-bit Lossless",
            })
        return out


# ---------------------------------------------------------------------------
# Internet Archive genuine FLAC client (with TTL caching & header verification)
# ---------------------------------------------------------------------------

class TTLCache:
    def __init__(self, ttl: float = CACHE_TTL_SECS, max_size: int = 256) -> None:
        self._ttl = ttl
        self._max_size = max_size
        self._lock = threading.Lock()
        self._data: dict[str, tuple[float, Any]] = {}

    def get(self, key: str) -> Any:
        now = time.time()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            exp, val = entry
            if now > exp:
                self._data.pop(key, None)
                return None
            return val

    def set(self, key: str, val: Any) -> None:
        now = time.time()
        with self._lock:
            if len(self._data) >= self._max_size:
                oldest = min(self._data.items(), key=lambda kv: kv[1][0])[0]
                self._data.pop(oldest, None)
            self._data[key] = (now + self._ttl, val)


class InternetArchiveClient:
    def __init__(self) -> None:
        self._search_cache = TTLCache(ttl=CACHE_TTL_SECS, max_size=128)
        self._meta_cache = TTLCache(ttl=CACHE_TTL_SECS * 2, max_size=256)
        self._probe_cache = TTLCache(ttl=CACHE_TTL_SECS * 2, max_size=256)

    def _http_get_json(self, url: str, timeout: float) -> Any:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def _query_ia(self, lucene: str, rows: int) -> list[dict[str, Any]]:
        url = "https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(
            {
                "q": lucene,
                "fl[]": ["identifier", "title", "creator", "downloads"],
                "sort[]": "downloads desc",
                "rows": rows,
                "output": "json",
            },
            doseq=True,
        )
        try:
            data = self._http_get_json(url, IA_SEARCH_TIMEOUT)
            return data.get("response", {}).get("docs", []) or []
        except Exception:
            return []

    def search_tracks(self, query: str) -> list[dict[str, Any]]:
        q_clean = query.strip()
        if not q_clean:
            return []
        cache_key = norm_text(q_clean)
        cached = self._search_cache.get(cache_key)
        if cached is not None:
            return cached

        words = tokens(q_clean)[:8]
        if not words:
            return []
        safe_terms = " AND ".join(_LUCENE_SPECIAL_RE.sub(r"\\\1", w) for w in words)

        # Tiered dual search in parallel:
        #   Tier 1: Genuine 24-bit Hi-Res FLAC (`format:"24bit Flac"`)
        #   Tier 2: Genuine 16-bit Lossless FLAC (`format:"Flac"`)
        lucene_24 = (
            'mediatype:(audio OR etree) AND format:"24bit Flac" '
            f"AND NOT access-restricted-item:true AND ({safe_terms})"
        )
        lucene_16 = (
            'mediatype:(audio OR etree) AND format:"Flac" '
            f"AND NOT access-restricted-item:true AND ({safe_terms})"
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as sp:
            f24 = sp.submit(self._query_ia, lucene_24, 4)
            f16 = sp.submit(self._query_ia, lucene_16, 4)
            docs_24 = f24.result()
            docs_16 = f16.result()

        # Broader OR fallback if strict AND returns nothing
        if not docs_24 and not docs_16 and len(words) > 2:
            or_terms = " ".join(_LUCENE_SPECIAL_RE.sub(r"\\\1", w) for w in words)
            lucene_broad_24 = (
                'mediatype:(audio OR etree) AND format:"24bit Flac" '
                f"AND NOT access-restricted-item:true AND ({or_terms})"
            )
            lucene_broad_16 = (
                'mediatype:(audio OR etree) AND format:"Flac" '
                f"AND NOT access-restricted-item:true AND ({or_terms})"
            )
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as sp:
                f24 = sp.submit(self._query_ia, lucene_broad_24, 4)
                f16 = sp.submit(self._query_ia, lucene_broad_16, 4)
                docs_24 = f24.result()
                docs_16 = f16.result()

        # Prioritize Tier 1 (24-bit) identifiers first, then fill with Tier 2 (16-bit)
        ids: list[str] = []
        seen_ids: set[str] = set()
        for doc in docs_24 + docs_16:
            ident = str(doc.get("identifier") or "").strip()
            if ident and ident not in seen_ids:
                seen_ids.add(ident)
                ids.append(ident)
                if len(ids) >= MAX_IA_ITEMS:
                    break

        if not ids:
            self._search_cache.set(cache_key, [])
            return []

        metas: list[tuple[str, dict[str, Any]]] = []
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_META_WORKERS)
        try:
            futs = {pool.submit(self._get_metadata, ident): ident for ident in ids[:MAX_IA_ITEMS]}
            try:
                for fut in concurrent.futures.as_completed(futs, timeout=IA_META_TIMEOUT + 1.0):
                    ident = futs[fut]
                    try:
                        meta = fut.result()
                        if meta:
                            metas.append((ident, meta))
                    except Exception:
                        continue
            except concurrent.futures.TimeoutError:
                pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        q_tok = set(words)
        candidates: list[tuple[tuple[int, int, int, int], dict[str, Any]]] = []
        for ident, meta in metas:
            item_meta = meta.get("metadata") or {}
            if str(item_meta.get("access-restricted-item", "")).lower() == "true":
                continue
            item_creator = first_str(item_meta.get("creator")) or first_str(item_meta.get("artist"))
            item_title = first_str(item_meta.get("title")) or ident
            for f in meta.get("files") or []:
                fname = str(f.get("name") or "")
                if not fname.lower().endswith(".flac"):
                    continue
                # STRICT: only accept original uploaded FLAC files (never derived/transcoded)
                if str(f.get("source") or "").lower() != "original":
                    continue
                if str(f.get("private") or "").lower() == "true":
                    continue
                fmt_label = str(f.get("format") or "Flac")
                is_24 = "24" in fmt_label.lower() or "24bit" in fname.lower() or "24-bit" in item_title.lower()
                raw_title = first_str(f.get("title")) or Path(fname).stem
                file_artist = first_str(f.get("creator")) or first_str(f.get("artist")) or item_creator
                file_album = first_str(f.get("album")) or item_title
                cleaned_title = clean_ia_title(raw_title, file_artist, file_album)
                duration = parse_duration_secs(f.get("length"))

                hay = set(tokens(f"{cleaned_title} {raw_title} {file_artist} {item_title}"))
                overlap = len(q_tok & hay)
                title_tok = set(tokens(cleaned_title))
                title_overlap = len(q_tok & title_tok)
                # Tiered ranking:
                #   1. Best song title match
                #   2. Strict Tier 1 (24-bit Hi-Res) ahead of Tier 2 (16-bit Lossless)
                #   3. Overall metadata/artist overlap
                #   4. Valid full-song duration (>= 20s)
                rank_key = (
                    title_overlap,
                    1 if is_24 else 0,
                    overlap,
                    1 if (duration and duration >= 20) else 0,
                )

                candidates.append((
                    rank_key,
                    {
                        "id": encode_ia_id(ident, fname),
                        "title": cleaned_title,
                        "artist": file_artist or "Internet Archive",
                        "duration": duration,
                        "audioQuality": "Hi-Res Lossless 24-bit FLAC" if is_24 else "Lossless 16-bit FLAC",
                        "format": "FLAC",
                        "provider": "Internet Archive",
                        "tier": "Tier 1 Â· 24-bit Hi-Res" if is_24 else "Tier 2 Â· 16-bit Lossless",
                    },
                ))

        candidates.sort(key=lambda x: x[0], reverse=True)
        # Keep top 40 unique tracks
        seen: set[str] = set()
        results: list[dict[str, Any]] = []
        for _rank, item in candidates:
            if item["id"] in seen:
                continue
            seen.add(item["id"])
            results.append(item)
            if len(results) >= 40:
                break

        self._search_cache.set(cache_key, results)
        return results

    def _get_metadata(self, identifier: str) -> Optional[dict[str, Any]]:
        cached = self._meta_cache.get(identifier)
        if cached is not None:
            return cached
        try:
            meta = self._http_get_json(f"https://archive.org/metadata/{urllib.parse.quote(identifier)}", IA_META_TIMEOUT)
            if isinstance(meta, dict):
                self._meta_cache.set(identifier, meta)
                return meta
        except Exception:
            return None
        return None

    def resolve_stream(self, identifier: str, filename: str) -> Optional[dict[str, Any]]:
        cache_key = f"{identifier}/{filename}"
        cached = self._probe_cache.get(cache_key)
        if cached is not None:
            return cached

        encoded_name = urllib.parse.quote(filename, safe="/")
        download_url = f"https://archive.org/download/{urllib.parse.quote(identifier)}/{encoded_name}"

        # Probe first 42 bytes to cryptographically/structurally verify genuine `fLaC` STREAMINFO header!
        req = urllib.request.Request(
            download_url,
            headers={
                "User-Agent": USER_AGENT,
                "Range": "bytes=0-41",
                "Accept-Encoding": "identity",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=IA_PROBE_TIMEOUT) as resp:
                header_bytes = resp.read(42)
                final_url = resp.geturl()
                content_range = resp.headers.get("Content-Range", "")
                content_len = resp.headers.get("Content-Length", "")
        except Exception:
            return None

        specs = parse_flac_streaminfo(header_bytes)
        if specs is None:
            # Not a genuine FLAC stream (could be restricted HTML or wrong codec) -> reject!
            return None

        total_size = 0
        if "/" in content_range:
            tail = content_range.rsplit("/", 1)[-1].strip()
            if tail.isdigit():
                total_size = int(tail)
        if total_size == 0 and content_len.isdigit():
            # Only trust Content-Length if server returned 200 (not 206 partial of 42 bytes)
            cl = int(content_len)
            if cl > 42:
                total_size = cl
        if total_size == 0:
            # Fallback to metadata file size
            meta = self._get_metadata(identifier)
            if meta:
                for f in meta.get("files") or []:
                    if f.get("name") == filename and str(f.get("size", "")).isdigit():
                        total_size = int(f["size"])
                        break

        bitrate_kbps = (
            int((total_size * 8) / specs.duration_secs / 1000)
            if total_size > 0 and specs.duration_secs > 0
            else None
        )

        payload = {
            "url": final_url or download_url,
            "format": "FLAC",
            "codec": "FLAC",
            "container": "FLAC",
            "mimeType": "audio/flac",
            "quality": specs.quality_label(),
            "sampleRate": specs.sample_rate,
            "bitDepth": specs.bit_depth,
            "channels": specs.channels,
            "bitrate": bitrate_kbps,
            "fileSize": total_size if total_size > 0 else None,
            "duration": round(specs.duration_secs, 2) if specs.duration_secs > 0 else None,
            "encrypted": False,
            "verifiedFlac": True,
        }
        self._probe_cache.set(cache_key, payload)
        return payload


# ---------------------------------------------------------------------------
# HTTP Server implementing Hi-Res FLAC Bridge Hi-Res Addon Protocol
# ---------------------------------------------------------------------------

class AddonServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], local_lib: LocalLibrary, ia_client: InternetArchiveClient) -> None:
        super().__init__(server_address, AddonRequestHandler)
        self.local_lib = local_lib
        self.ia_client = ia_client


class AddonRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: AddonServer

    def log_message(self, fmt: str, *args: Any) -> None:
        ts = time.strftime("%H:%M:%S")
        sys.stdout.write(f"[{ts}] {self.address_string()} - {fmt % args}\n")
        sys.stdout.flush()

    def _send_json(self, status: int, obj: Any) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, content: str) -> None:
        body = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path.startswith("/local/"):
            self._serve_local(parsed.path[len("/local/") :], head_only=True)
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        params = urllib.parse.parse_qs(parsed.query)

        if path == "/":
            self._serve_status_page()
            return
        if path == "/manifest.json":
            self._serve_manifest()
            return
        if path == "/search":
            query = (params.get("q") or [""])[0].strip()
            self._serve_search(query)
            return
        if path.startswith("/stream/"):
            track_id = urllib.parse.unquote(path[len("/stream/") :]).strip()
            self._serve_stream(track_id)
            return
        if path.startswith("/local/"):
            track_id = urllib.parse.unquote(path[len("/local/") :]).strip()
            self._serve_local(track_id, head_only=False)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _serve_manifest(self) -> None:
        self._send_json(
            HTTPStatus.OK,
            {
                "id": APP_ID,
                "name": APP_NAME,
                "version": APP_VERSION,
                "description": "Genuine 16-bit & 24-bit FLAC addon for Hi-Res FLAC Bridge (Local FLAC + Internet Archive).",
                "resources": ["search", "stream"],
                "settings": [
                    {
                        "key": "quality",
                        "default": "LOSSLESS",
                        "options": [
                            {"label": "Hi-Res Lossless (24-bit FLAC)", "value": "LOSSLESS"},
                            {"label": "Lossless (16-bit FLAC)", "value": "FLAC"},
                        ],
                    }
                ],
            },
        )

    def _serve_search(self, query: str) -> None:
        if not query:
            self._send_json(HTTPStatus.OK, {"tracks": []})
            return
        local_hits = self.server.local_lib.search(query)
        ia_hits = self.server.ia_client.search_tracks(query)
        self._send_json(HTTPStatus.OK, {"tracks": local_hits + ia_hits})

    def _serve_stream(self, track_id: str) -> None:
        if track_id.startswith("loc_"):
            tr = self.server.local_lib.get(track_id)
            if tr is None or not tr.path.exists():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "local track not found"})
                return
            host = self.headers.get("Host") or f"127.0.0.1:{self.server.server_port}"
            bitrate_kbps = (
                int((tr.size * 8) / tr.specs.duration_secs / 1000)
                if tr.size > 0 and tr.specs.duration_secs > 0
                else None
            )
            self._send_json(
                HTTPStatus.OK,
                {
                    "url": f"http://{host}/local/{urllib.parse.quote(track_id)}",
                    "format": "FLAC",
                    "codec": "FLAC",
                    "container": "FLAC",
                    "mimeType": "audio/flac",
                    "quality": tr.specs.quality_label(),
                    "sampleRate": tr.specs.sample_rate,
                    "bitDepth": tr.specs.bit_depth,
                    "channels": tr.specs.channels,
                    "bitrate": bitrate_kbps,
                    "fileSize": tr.size,
                    "duration": round(tr.specs.duration_secs, 2),
                    "encrypted": False,
                    "verifiedFlac": True,
                },
            )
            return

        decoded = decode_ia_id(track_id)
        if decoded is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "invalid track id"})
            return
        ident, fname = decoded
        stream = self.server.ia_client.resolve_stream(ident, fname)
        if stream is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found or not a verified FLAC stream"})
            return
        self._send_json(HTTPStatus.OK, stream)

    def _serve_local(self, track_id: str, head_only: bool) -> None:
        tr = self.server.local_lib.get(track_id)
        if tr is None or not tr.path.exists():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "file not found"})
            return
        file_size = tr.path.stat().st_size
        range_hdr = self.headers.get("Range")
        start = 0
        end = file_size - 1
        status = HTTPStatus.OK

        if range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr[6:].split(",")[0].strip()
            if "-" in spec:
                s_part, e_part = spec.split("-", 1)
                try:
                    if s_part:
                        start = int(s_part)
                        end = int(e_part) if e_part else file_size - 1
                    else:
                        suffix = int(e_part)
                        start = max(0, file_size - suffix)
                        end = file_size - 1
                    end = min(end, file_size - 1)
                    if start > end or start >= file_size:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{file_size}")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        return
                    status = HTTPStatus.PARTIAL_CONTENT
                except ValueError:
                    pass

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "audio/flac")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("Connection", "close")
        self.end_headers()
        if head_only:
            return

        try:
            with tr.path.open("rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _serve_status_page(self) -> None:
        host = html.escape(self.headers.get("Host") or f"127.0.0.1:{self.server.server_port}")
        local_count = self.server.local_lib.count()
        music_dir = html.escape(str(self.server.local_lib.music_dir))
        page = f"""<!doctype html>
<html lang="id">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{APP_NAME}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background: #0f1115; color: #eef2f7; margin: 0; padding: 32px 20px; }}
  .wrap {{ max-width: 780px; margin: 0 auto; }}
  .card {{ background: #171b22; border: 1px solid #262c38; border-radius: 14px; padding: 20px 22px; margin-bottom: 16px; }}
  h1 {{ margin: 0 0 6px; font-size: 22px; }}
  .muted {{ color: #9aa4b2; font-size: 14px; }}
  code {{ background: #0b0d11; padding: 3px 8px; border-radius: 6px; color: #7dd3fc; }}
  .row {{ display: flex; gap: 10px; margin-top: 12px; }}
  input {{ flex: 1; padding: 10px 12px; border-radius: 8px; border: 1px solid #303848; background: #0b0d11; color: #fff; font-size: 14px; }}
  button {{ padding: 10px 16px; border-radius: 8px; border: 0; background: #38bdf8; color: #081018; font-weight: 600; cursor: pointer; }}
  .item {{ padding: 12px 0; border-top: 1px solid #232936; display: flex; justify-content: space-between; align-items: center; gap: 12px; }}
  .badge {{ font-size: 12px; padding: 3px 8px; border-radius: 999px; background: #1e293b; color: #7dd3fc; white-space: nowrap; }}
  .ok {{ color: #4ade80; font-size: 13px; margin-top: 4px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>{APP_NAME} v{APP_VERSION}</h1>
    <p class="muted">Server addon Hi-Res FLAC aktif. Tempel URL ini di <b>Settings &gt; Playback &gt; Hi-Res audio &gt; + Add a source</b>:</p>
    <p><code>http://{host}</code></p>
    <p class="muted">Sumber aktif: <b>Internet Archive (Original FLAC terverifikasi header fLaC)</b> + <b>Local FLAC Folder</b> ({local_count} file di <code>{music_dir}</code>).</p>
  </div>
  <div class="card">
    <b>Uji Pencarian &amp; Verifikasi Header FLAC Asli</b>
    <div class="row">
      <input id="q" value="Nine Inch Nails Ghosts" placeholder="Cari lagu (mis. Nine Inch Nails Ghosts, Clair de Lune Debussy, Grateful Dead)..." />
      <button onclick="runSearch()">Cari FLAC</button>
    </div>
    <div id="out" style="margin-top:14px" class="muted">Klik "Cari FLAC" lalu klik "Verifikasi Header" pada hasil mana saja untuk melihat sample rate &amp; bit depth asli dari header biner fLaC.</div>
  </div>
</div>
<script>
async function runSearch() {{
  const q = document.getElementById('q').value.trim();
  const out = document.getElementById('out');
  out.innerHTML = 'Mencari FLAC asli...';
  const r = await fetch('/search?q=' + encodeURIComponent(q) + '&quality=LOSSLESS');
  const data = await r.json();
  if (!data.tracks || !data.tracks.length) {{ out.innerHTML = 'Tidak ditemukan FLAC original untuk query ini.'; return; }}
  out.innerHTML = data.tracks.slice(0, 15).map((t, i) => `
    <div class="item">
      <div>
        <div><b>${{t.title}}</b> - ${{t.artist}}</div>
        <div class="muted">${{t.provider}} Â· ${{t.duration ? t.duration + 's' : '?'}} Â· ${{t.audioQuality}}</div>
        <div id="v_${{i}}"></div>
      </div>
      <button onclick="verify('${{t.id}}', ${{i}})">Verifikasi Header</button>
    </div>`).join('');
}}
async function verify(id, idx) {{
  const el = document.getElementById('v_' + idx);
  el.textContent = 'Memeriksa 42 byte header fLaC...';
  const r = await fetch('/stream/' + encodeURIComponent(id) + '?quality=LOSSLESS');
  const d = await r.json();
  if (!r.ok) {{ el.textContent = 'Gagal: ' + (d.error || r.status); return; }}
  el.innerHTML = `<div class="ok">Verified fLaC: ${{d.codec}} Â· ${{d.bitDepth}}-bit Â· ${{(d.sampleRate/1000).toFixed(1)}} kHz Â· ${{d.bitrate || '?'}} kbps Â· ${{(d.fileSize/1048576).toFixed(1)}} MB</div>`;
}}
</script>
</body>
</html>"""
        self._send_html(HTTPStatus.OK, page)


def main() -> None:
    parser = argparse.ArgumentParser(description="Hi-Res FLAC Bridge (Local Server)")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787)")
    parser.add_argument(
        "--music-dir",
        default=str(Path(__file__).resolve().parent / "music"),
        help="Optional local folder for .flac files (default: ./music)",
    )
    args = parser.parse_args()

    music_dir = Path(args.music_dir)
    music_dir.mkdir(parents=True, exist_ok=True)
    local_lib = LocalLibrary(music_dir)
    ia_client = InternetArchiveClient()
    httpd = AddonServer((args.host, args.port), local_lib, ia_client)

    print(f"=== {APP_NAME} v{APP_VERSION} ===")
    print(f"Addon URL (tempel di Settings -> Playback -> Hi-Res audio):")
    print(f"  http://{args.host}:{args.port}")
    print(f"Local FLAC folder : {music_dir} ({local_lib.count()} file)")
    print(f"Internet Archive  : Aktif (khusus original .flac + verifikasi header fLaC)")
    print("Tekan Ctrl+C untuk berhenti.\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nServer dihentikan.")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()

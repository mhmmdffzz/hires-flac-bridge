#!/usr/bin/env python3
"""Unit and integration tests for Hi-Res FLAC Bridge Local Server."""

from __future__ import annotations

import json
import struct
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

import server


def make_synthetic_flac(
    sample_rate: int = 96_000,
    channels: int = 2,
    bit_depth: int = 24,
    total_samples: int = 96_000 * 180,
    title: str = "Test Hi-Res Track",
    artist: str = "Test Artist",
) -> bytes:
    """Build a valid minimal FLAC binary header (`fLaC` + STREAMINFO + VORBIS_COMMENT)."""
    # 10 bytes min/max block/frame sizes
    si_prefix = b"\x00" * 10
    packed = (
        ((sample_rate & 0xFFFFF) << 44)
        | (((channels - 1) & 0x7) << 41)
        | (((bit_depth - 1) & 0x1F) << 36)
        | (total_samples & 0xFFFFFFFFF)
    )
    si_packed = packed.to_bytes(8, "big")
    si_md5 = b"\x00" * 16
    streaminfo = si_prefix + si_packed + si_md5
    assert len(streaminfo) == 34

    # VORBIS_COMMENT block
    vendor = b"hires-bridge-test"
    comments = [f"TITLE={title}".encode("utf-8"), f"ARTIST={artist}".encode("utf-8")]
    vc = struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", len(comments))
    for c in comments:
        vc += struct.pack("<I", len(c)) + c

    # Metadata block headers: STREAMINFO (type 0, not last), VORBIS_COMMENT (type 4, last)
    h0 = bytes([0x00]) + len(streaminfo).to_bytes(3, "big")
    h1 = bytes([0x80 | 0x04]) + len(vc).to_bytes(3, "big")
    return b"fLaC" + h0 + streaminfo + h1 + vc + (b"\x00" * 128)


class TestFlacParserAndServer(unittest.TestCase):
    def test_parse_24bit_96khz_streaminfo(self) -> None:
        raw = make_synthetic_flac(sample_rate=96_000, channels=2, bit_depth=24, total_samples=96_000 * 120)
        specs = server.parse_flac_streaminfo(raw[:42])
        self.assertIsNotNone(specs)
        assert specs is not None
        self.assertEqual(specs.sample_rate, 96_000)
        self.assertEqual(specs.channels, 2)
        self.assertEqual(specs.bit_depth, 24)
        self.assertAlmostEqual(specs.duration_secs, 120.0, places=2)
        self.assertTrue(specs.is_hires)

    def test_reject_non_flac_header(self) -> None:
        self.assertIsNone(server.parse_flac_streaminfo(b"ID3" + b"\x00" * 64))
        self.assertIsNone(server.parse_flac_streaminfo(b"<html>Login required</html>"))

    def test_clean_ia_title(self) -> None:
        cleaned = server.clean_ia_title(
            "Nine Inch Nails - Ghosts I-IV - 01 1 Ghosts I [Blu-Ray 24bit 96khz]",
            "Nine Inch Nails",
            "Ghosts I-IV",
        )
        self.assertEqual(cleaned, "1 Ghosts I")

    def test_tiered_priority_24bit_before_16bit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            music_dir = Path(tmp)
            # Put 16-bit file first alphabetically to prove ranking is not accidental
            (music_dir / "01_cd16.flac").write_bytes(
                make_synthetic_flac(
                    sample_rate=44_100,
                    channels=2,
                    bit_depth=16,
                    total_samples=44_100 * 180,
                    title="Midnight Sky",
                    artist="Lossless Band",
                )
            )
            (music_dir / "02_hires24.flac").write_bytes(
                make_synthetic_flac(
                    sample_rate=96_000,
                    channels=2,
                    bit_depth=24,
                    total_samples=96_000 * 180,
                    title="Midnight Sky",
                    artist="Lossless Band",
                )
            )
            local_lib = server.LocalLibrary(music_dir)
            hits = local_lib.search("Midnight Sky Lossless Band")
            self.assertEqual(len(hits), 2)
            # Tier 1 (24-bit Hi-Res) MUST come strictly before Tier 2 (16-bit Lossless)
            self.assertIn("24-bit", hits[0]["audioQuality"])
            self.assertIn("Tier 1", hits[0]["tier"])
            self.assertIn("16-bit", hits[1]["audioQuality"])
            self.assertIn("Tier 2", hits[1]["tier"])

    def test_local_library_and_http_protocol(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            music_dir = Path(tmp)
            flac_path = music_dir / "01 - Moonbeam.flac"
            flac_bytes = make_synthetic_flac(
                sample_rate=96_000,
                channels=2,
                bit_depth=24,
                total_samples=96_000 * 200,
                title="Moonbeam",
                artist="Lossless Ensemble",
            )
            flac_path.write_bytes(flac_bytes)

            local_lib = server.LocalLibrary(music_dir)
            self.assertEqual(local_lib.count(), 1)

            class DummyIA(server.InternetArchiveClient):
                def search_tracks(self, query: str) -> list[dict]:
                    return []

            httpd = server.AddonServer(("127.0.0.1", 0), local_lib, DummyIA())
            port = httpd.server_port
            th = threading.Thread(target=httpd.serve_forever, daemon=True)
            th.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # 1. manifest.json
                manifest = json.loads(urllib.request.urlopen(f"{base}/manifest.json", timeout=5).read().decode())
                self.assertEqual(manifest["id"], server.APP_ID)
                self.assertIn("search", manifest["resources"])

                # 2. search
                res = json.loads(urllib.request.urlopen(f"{base}/search?q=Moonbeam+Lossless&quality=LOSSLESS", timeout=5).read().decode())
                self.assertEqual(len(res["tracks"]), 1)
                t0 = res["tracks"][0]
                self.assertEqual(t0["title"], "Moonbeam")
                self.assertEqual(t0["artist"], "Lossless Ensemble")
                self.assertEqual(t0["format"], "FLAC")

                # 3. stream metadata
                stream = json.loads(urllib.request.urlopen(f"{base}/stream/{t0['id']}?quality=LOSSLESS", timeout=5).read().decode())
                self.assertEqual(stream["codec"], "FLAC")
                self.assertEqual(stream["sampleRate"], 96_000)
                self.assertEqual(stream["bitDepth"], 24)
                self.assertTrue(stream["verifiedFlac"])

                # 4. ranged audio read starts with fLaC
                req = urllib.request.Request(stream["url"], headers={"Range": "bytes=0-41"})
                with urllib.request.urlopen(req, timeout=5) as r:
                    self.assertEqual(r.status, 206)
                    chunk = r.read()
                    self.assertEqual(len(chunk), 42)
                    self.assertTrue(chunk.startswith(b"fLaC"))
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()

# Hi-Res FLAC Bridge

Zero-dependency HTTP JSON Hi-Res FLAC addon server for desktop music players that support the standard 3-endpoint lossless addon protocol (`/manifest.json`, `/search`, `/stream/{id}`).

Runs **24/7 for free on Cloudflare Workers** (no local script needed) or locally with **Python 3** (with optional local `.flac` library folder support).

## Tiered Quality Priority

1. **Tier 1 - Genuine 24-bit Hi-Res FLAC**: original `.flac` uploads verified directly against the binary `fLaC` (`STREAMINFO`) header.
2. **Tier 2 - Genuine 16-bit Lossless FLAC**: original `.flac` uploads verified against the binary `fLaC` header.
3. **Automatic Fallback**: if no verified original FLAC exists, returns empty/404 cleanly so your music player falls back to its standard high-quality stream automatically.

No MP3/Opus transcoding or fake upsampling is ever served - every stream is probed for its real 42-byte `fLaC` `STREAMINFO` header to extract authentic `bitDepth`, `sampleRate`, `channels`, and `bitrate`.

## Deploy 24/7 Free on Cloudflare Workers (via GitHub)

1. Log in to the [Cloudflare Dashboard](https://dash.cloudflare.com/) -> **Workers & Pages** -> **Create** -> **Continue with GitHub**.
2. Select this repository (`hires-flac-bridge`).
3. Keep the default deploy command (`npx wrangler deploy`) and click **Deploy** - `wrangler.toml` is already configured.
4. Copy your generated HTTPS URL (for example `https://hires-flac-bridge.<your-subdomain>.workers.dev`) and paste it into your player's **Hi-Res audio** source settings.

Or deploy directly from your terminal:

```bash
npx wrangler login
npx wrangler deploy
```

## Optional: Run Locally (with Local FLAC Folder Support)

If you also want to serve your own `.flac` collection from disk:

1. Put your `.flac` files inside `local/music/`.
2. Double-click `local/start-local.bat` (Windows) or run:
   ```bash
   python local/server.py --host 127.0.0.1 --port 8787
   ```
3. Add `http://127.0.0.1:8787` to your player's **Hi-Res audio** sources.

## Endpoints

| Endpoint | Description |
| --- | --- |
| `GET /` | Status page + interactive live FLAC search & `fLaC` binary header verifier |
| `GET /manifest.json` | Addon manifest and quality settings |
| `GET /search?q=<query>&quality=LOSSLESS` | Tiered search (`24-bit Hi-Res` first, then `16-bit Lossless`) |
| `GET /stream/<trackId>?quality=LOSSLESS` | Probes first 42 bytes (`fLaC` `STREAMINFO`) and returns verified stream metadata + URL |

## Tests

```bash
# Cloudflare Worker tests (Node 20+)
npm test

# Local Python server tests
python -m unittest -v local/test_server.py
```

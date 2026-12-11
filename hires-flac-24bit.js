const bridgeUrl = "https://hires-flac-bridge.mhmmdffzz-audio.workers.dev";
const hiResFormat = "Hi-Res Lossless 24-bit FLAC";

async function searchTracks(query, limit) {
  const text = String(query || "").trim();
  if (!text) return { tracks: [], total: 0 };

  const response = await fetch(
    bridgeUrl + "/search?quality=LOSSLESS&q=" + encodeURIComponent(text)
  );
  if (!response.ok) return { tracks: [], total: 0 };

  const data = await response.json();
  const candidates = Array.isArray(data.tracks) ? data.tracks : [];
  const tracks = candidates
    .filter(track => track && track.id && track.title && track.audioQuality === hiResFormat)
    .map(track => ({
      id: track.id,
      title: track.title,
      artist: track.artist || "",
      album: track.album || "",
      duration: Math.max(0, Math.round(Number(track.duration) || 0)),
      format: "FLAC",
      audioQuality: hiResFormat
    }));

  const maxResults = Number.isInteger(limit) && limit > 0 ? limit : 20;
  return { tracks: tracks.slice(0, maxResults), total: tracks.length };
}

async function getTrackStreamUrl(trackId) {
  if (typeof trackId !== "string" || !trackId.startsWith("ia_")) {
    return { streamUrl: null };
  }

  const response = await fetch(
    bridgeUrl + "/stream/" + encodeURIComponent(trackId) + "?quality=LOSSLESS"
  );
  if (!response.ok) return { streamUrl: null };

  const stream = await response.json();
  if (
    stream.verifiedFlac !== true ||
    stream.codec !== "FLAC" ||
    stream.bitDepth !== 24 ||
    !Number.isFinite(stream.sampleRate) ||
    stream.sampleRate < 48000 ||
    typeof stream.url !== "string" ||
    !stream.url.startsWith("https://")
  ) {
    return { streamUrl: null };
  }

  return {
    streamUrl: stream.url,
    track: {
      id: trackId,
      audioQuality: hiResFormat,
      mimeType: "audio/flac",
      bitDepth: stream.bitDepth,
      sampleRate: stream.sampleRate
    }
  };
}

module.exports = { searchTracks, getTrackStreamUrl };

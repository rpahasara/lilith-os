/**
 * Getting Hsin's VRM bytes to the loader intact, whatever sits in between.
 *
 * 2026-12-10: the packaged Next 16.4.5 server dropped `Content-Encoding: gzip`
 * from the avatar route while still sending the compressed bytes, so every
 * browser without a cached copy handed gzip to GLTFLoader ("Unexpected token
 * … is not valid JSON") and she never appeared on phones. The delivery now
 * depends on no encoding header:
 *
 *   1. /avatar/hsin-<v>.vrm.gz — the packaged gzip copy as plain bytes,
 *      decompressed here (DecompressionStream). About a third of the size.
 *   2. /avatar/hsin-<v>.vrm — the original bytes (local dev has no gzip copy,
 *      and browsers without DecompressionStream use this).
 *
 * Every result is checked before parsing: a VRM is a binary glTF whose header
 * states its own total length, so wrong bytes (gzip, an HTML error page) and
 * a cut-off download are both caught. Gzip bytes arriving on the .vrm URL are
 * decompressed rather than rejected, and an incomplete download is fetched
 * once more bypassing the HTTP cache (`cache: "reload"`), so a damaged cached
 * copy is replaced instead of being reused for a year.
 *
 * The bytes handed on are exactly the original VRM: nothing about her model,
 * textures or materials is changed.
 */

const GLB_MAGIC = 0x46546c67; // "glTF"

/** Why these bytes are not a complete VRM/GLB, or null when they are. */
export function glbProblem(buffer: ArrayBuffer): string | null {
  if (buffer.byteLength < 20) return `too short (${buffer.byteLength} bytes)`;
  const view = new DataView(buffer);
  if (view.getUint32(0, true) !== GLB_MAGIC) {
    return isGzip(buffer) ? "gzip-compressed bytes, not a VRM" : "not a VRM (no glTF signature)";
  }
  if (view.getUint32(4, true) !== 2) return `unsupported glTF container version ${view.getUint32(4, true)}`;
  const declared = view.getUint32(8, true);
  if (declared !== buffer.byteLength) return `incomplete: ${buffer.byteLength} of ${declared} bytes`;
  return null;
}

export function isGzip(buffer: ArrayBuffer): boolean {
  if (buffer.byteLength < 2) return false;
  const b = new Uint8Array(buffer, 0, 2);
  return b[0] === 0x1f && b[1] === 0x8b;
}

export type FetchLike = (url: string, init?: RequestInit) => Promise<Response>;
export type Gunzip = (body: ReadableStream<Uint8Array>) => Promise<ArrayBuffer>;

/** The browser's own gzip decoder, or null where it is missing. */
export function browserGunzip(): Gunzip | null {
  if (typeof DecompressionStream === "undefined") return null;
  return (body) => new Response(body.pipeThrough(new DecompressionStream("gzip") as unknown as ReadableWritablePair<Uint8Array, Uint8Array>)).arrayBuffer();
}

export interface AvatarBytes {
  buffer: ArrayBuffer;
  /** Which path delivered them (for diagnostics). */
  via: "gzip-copy" | "original" | "original-gzip-bytes" | "original-reload";
}

export interface AvatarFetchOptions {
  fetchImpl?: FetchLike;
  gunzip?: Gunzip | null;
}

function bytesToStream(buffer: ArrayBuffer): ReadableStream<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new Uint8Array(buffer));
      controller.close();
    },
  });
}

/**
 * Fetch the avatar at `url` (the versioned .vrm URL, or any GLB URL) and
 * return verified bytes, or throw an Error that says what was wrong.
 */
export async function fetchAvatarBytes(url: string, options: AvatarFetchOptions = {}): Promise<AvatarBytes> {
  const fetchImpl: FetchLike = options.fetchImpl ?? ((u, init) => fetch(u, init));
  const gunzip = options.gunzip === undefined ? browserGunzip() : options.gunzip;
  const problems: string[] = [];

  // 1. The packaged gzip copy (only versioned avatar URLs have one).
  if (gunzip && /\/avatar\/hsin-[0-9a-f]{16}\.vrm$/.test(url)) {
    try {
      const res = await fetchImpl(`${url}.gz`);
      if (res.ok && res.body) {
        const buffer = await gunzip(res.body);
        const problem = glbProblem(buffer);
        if (!problem) return { buffer, via: "gzip-copy" };
        problems.push(`gzip copy: ${problem}`);
      } else if (res.status !== 404) {
        problems.push(`gzip copy: HTTP ${res.status}`);
      }
    } catch (error) {
      problems.push(`gzip copy: ${error instanceof Error ? error.message : String(error)}`);
    }
  }

  // 2. The original bytes; a damaged cached copy is fetched once more from the network.
  for (const cache of ["default", "reload"] as const) {
    let res: Response;
    try {
      res = await fetchImpl(url, cache === "reload" ? { cache: "reload" } : undefined);
    } catch (error) {
      problems.push(`original: ${error instanceof Error ? error.message : String(error)}`);
      continue;
    }
    if (!res.ok) {
      problems.push(`original: HTTP ${res.status}`);
      break;
    }
    const label = `original${cache === "reload" ? " (reloaded)" : ""}`;
    let buffer: ArrayBuffer;
    try {
      buffer = await res.arrayBuffer();
    } catch (error) {
      // an interrupted download: fetch it fresh
      problems.push(`${label}: ${error instanceof Error ? error.message : String(error)}`);
      continue;
    }
    if (gunzip && isGzip(buffer)) {
      try {
        buffer = await gunzip(bytesToStream(buffer));
      } catch (error) {
        // corrupted gzip bytes: fetch them fresh
        problems.push(`${label} (gzip bytes): ${error instanceof Error ? error.message : String(error)}`);
        continue;
      }
      const problem = glbProblem(buffer);
      if (!problem) return { buffer, via: "original-gzip-bytes" };
      problems.push(`${label} (gzip bytes): ${problem}`);
      continue;
    }
    const problem = glbProblem(buffer);
    if (!problem) return { buffer, via: cache === "reload" ? "original-reload" : "original" };
    problems.push(`${label}: ${problem}`);
  }

  throw new Error(`avatar bytes not usable — ${problems.join("; ") || "no response"}`);
}

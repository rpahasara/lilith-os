/**
 * Hsin avatar delivery (server-only).
 *
 * The original VRM in public/ stays the single source of truth and is never
 * modified. The app loads it from a versioned URL, /avatar/hsin-<version>.vrm,
 * where <version> is the first 16 hex of the file's SHA-256, computed at build
 * time. Because the URL changes whenever the bytes change, the response can be
 * cached as immutable.
 *
 * Caching is `private`: the browser of the signed-in owner caches it, but no
 * shared cache (including Cloudflare's edge) may store it, so the avatar is
 * never served to anyone who has not passed Cloudflare Access + the app's own
 * check. Packaging (scripts/package-web.mjs) adds a gzip copy next to the server
 * (avatar-cache/hsin-<version>.vrm.gz, about 31% of the original).
 *
 * The gzip copy is its own resource, /avatar/hsin-<version>.vrm.gz, served as
 * plain `application/gzip` bytes that the browser decompresses itself
 * (DecompressionStream, see components/presence/avatar-loader). It is NEVER
 * sent as `Content-Encoding: gzip` on the .vrm URL: the packaged Next 16.4.5
 * server drops that header (and Content-Length) from this route while still
 * sending the compressed bytes, so every browser without a cached copy got
 * gzip labelled as a VRM and could not read her ("the renderer failed",
 * 2026-12-10). Nothing here depends on an encoding header surviving Next or
 * Cloudflare: /avatar/hsin-<version>.vrm is always the original bytes.
 */
import { createHash } from "node:crypto";
import { createReadStream, existsSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";

export const AVATAR_SOURCE = "public/assets/avatars/Hsin_FINAL_EXPORT_WORKING_FIXED.vrm";
export const AVATAR_CACHE_DIR = "avatar-cache";
export const AVATAR_CONTENT_TYPE = "model/gltf-binary";
export const AVATAR_CACHE_CONTROL = "private, max-age=31536000, immutable";
const VERSION = /^[0-9a-f]{16}$/;

/**
 * True only for a real binary glTF (GLB/VRM): "glTF" magic, version 2, and a
 * declared total length equal to the file size. The avatar is stored in Git LFS,
 * so a checkout without LFS contains a small text pointer instead; releases must
 * refuse that rather than ship a broken Hsin.
 */
export function looksLikeGlb(bytes: Uint8Array): boolean {
  if (bytes.length < 20) return false;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  return view.getUint32(0, true) === 0x46546c67 && view.getUint32(4, true) === 2 && view.getUint32(8, true) === bytes.length;
}

export function isLfsPointer(bytes: Uint8Array): boolean {
  return bytes.length < 1024 && new TextDecoder().decode(bytes.subarray(0, 64)).startsWith("version https://git-lfs.github.com/spec/");
}

/** First 16 hex of the SHA-256 of a file. Build/packaging time only (reads the whole file). */
export function versionOfFile(path: string): string {
  const hash = createHash("sha256");
  hash.update(readFileSync(path));
  return hash.digest("hex").slice(0, 16);
}

export function versionedAvatarName(version: string): string {
  return `hsin-${version}.vrm`;
}

/** The packaged gzip copy, as its own URL (plain gzip bytes, no Content-Encoding). */
export function versionedAvatarGzipName(version: string): string {
  return `${versionedAvatarName(version)}.gz`;
}

export const AVATAR_GZIP_CONTENT_TYPE = "application/gzip";

export function acceptsGzip(acceptEncoding: string | null): boolean {
  if (!acceptEncoding) return false;
  return acceptEncoding.split(",").some((part) => {
    const [name, ...params] = part.trim().toLowerCase().split(";");
    if (name !== "gzip" && name !== "*") return false;
    const q = params.map((p) => p.trim()).find((p) => p.startsWith("q="));
    return q === undefined || Number(q.slice(2)) > 0;
  });
}

export interface AvatarRequest {
  name: string;
  version: string | undefined;
  method: "GET" | "HEAD";
  /** Not used for the response: there is no content negotiation (see the file header). */
  acceptEncoding?: string | null;
  ifNoneMatch: string | null;
  root?: string; // server working directory (standalone root when packaged)
}

/**
 * A web stream over a file that stops reading when the client goes away.
 * (`Readable.toWeb` kept pushing into a closed controller after a cancelled
 * download and crashed the request with "Controller is already closed".)
 */
export function fileBody(path: string): ReadableStream<Uint8Array> {
  const file = createReadStream(path);
  let done = false;
  const finish = () => {
    done = true;
    file.destroy();
  };
  return new ReadableStream<Uint8Array>({
    start(controller) {
      file.on("data", (chunk) => {
        if (done) return;
        try {
          controller.enqueue(new Uint8Array(chunk as Buffer));
          if ((controller.desiredSize ?? 1) <= 0) file.pause();
        } catch {
          finish();
        }
      });
      file.on("end", () => {
        if (done) return;
        done = true;
        try {
          controller.close();
        } catch {
          /* already cancelled */
        }
      });
      file.on("error", (error) => {
        if (done) return;
        done = true;
        try {
          controller.error(error);
        } catch {
          /* already cancelled */
        }
      });
    },
    pull() {
      if (!done) file.resume();
    },
    cancel() {
      finish();
    },
  });
}

/**
 * Build the avatar response. Pure apart from reading the files it serves.
 * `/avatar/hsin-<v>.vrm` is the original bytes; `/avatar/hsin-<v>.vrm.gz` the
 * packaged gzip copy as plain bytes (404 when not packaged, e.g. local dev).
 * Neither ever carries Content-Encoding.
 */
export function avatarResponse(req: AvatarRequest): Response {
  const root = req.root ?? process.cwd();
  const notFound = () => new Response("Not found", { status: 404, headers: { "cache-control": "no-store" } });
  if (!req.version || !VERSION.test(req.version)) return notFound();
  const gzip = req.name === versionedAvatarGzipName(req.version);
  if (!gzip && req.name !== versionedAvatarName(req.version)) return notFound();
  const path = gzip ? join(root, AVATAR_CACHE_DIR, versionedAvatarGzipName(req.version)) : join(root, AVATAR_SOURCE);
  if (!existsSync(path)) return notFound();
  const etag = `"${req.version}${gzip ? "-gz" : ""}"`;
  const headers: Record<string, string> = {
    "content-type": gzip ? AVATAR_GZIP_CONTENT_TYPE : AVATAR_CONTENT_TYPE,
    "cache-control": AVATAR_CACHE_CONTROL,
    etag,
    "x-content-type-options": "nosniff",
  };
  const matches = (req.ifNoneMatch ?? "").split(",").map((t) => t.trim().replace(/^W\//, "")).includes(etag);
  if (matches) return new Response(null, { status: 304, headers });
  headers["content-length"] = String(statSync(path).size);
  if (req.method === "HEAD") return new Response(null, { status: 200, headers });
  return new Response(fileBody(path), { status: 200, headers });
}

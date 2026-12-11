/**
 * Headless regression test for avatar delivery (lib/presence/avatar-bytes):
 * the 2026-12-10 failure was gzip bytes on the .vrm URL with the
 * Content-Encoding header dropped, which no browser could read. The loader must
 * hand GLTFLoader exactly the original VRM bytes whatever the server sent,
 * and must not reuse a cut-off cached copy. Run by `npm run test:core`.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { gunzipSync, gzipSync } from "node:zlib";
import { fetchAvatarBytes, glbProblem, type FetchLike, type Gunzip } from "./avatar-bytes";

interface Result {
  name: string;
  pass: boolean;
  detail?: string;
}

function fakeGlb(payload: number): ArrayBuffer {
  const total = 20 + payload;
  const buf = new ArrayBuffer(total);
  const view = new DataView(buf);
  view.setUint32(0, 0x46546c67, true);
  view.setUint32(4, 2, true);
  view.setUint32(8, total, true);
  for (let i = 12; i < total; i++) view.setUint8(i, (i * 31) % 251);
  return buf;
}

const nodeGunzip: Gunzip = async (body) => {
  const raw = Buffer.from(await new Response(body).arrayBuffer());
  const out = gunzipSync(raw);
  return out.buffer.slice(out.byteOffset, out.byteOffset + out.byteLength) as ArrayBuffer;
};

const same = (a: ArrayBuffer, b: ArrayBuffer) => Buffer.from(a).equals(Buffer.from(b));
const URL_V = "/avatar/hsin-0123456789abcdef.vrm";

type Route = (url: string, init?: RequestInit) => Response;
function server(route: Route) {
  const calls: string[] = [];
  const fetchImpl: FetchLike = async (url, init) => {
    calls.push(`${url}${init?.cache ? `#${init.cache}` : ""}`);
    return route(url, init);
  };
  return { fetchImpl, calls };
}
const bytes = (b: ArrayBuffer | Buffer, status = 200) => new Response(new Uint8Array(b as ArrayBuffer), { status });

export async function runAvatarBytesSelfTest(): Promise<Result[]> {
  const out: Result[] = [];
  const check = (name: string, pass: boolean, detail?: string) => out.push({ name: `avatar-bytes: ${name}`, pass, detail });
  const glb = fakeGlb(4000);
  const gz = gzipSync(Buffer.from(glb));

  check("a complete GLB passes; gzip, truncation and foreign bytes are named",
    glbProblem(glb) === null && glbProblem(gz.buffer.slice(gz.byteOffset, gz.byteOffset + gz.length) as ArrayBuffer) === "gzip-compressed bytes, not a VRM" &&
      /^incomplete: 2000 of 4020 bytes$/.test(glbProblem(glb.slice(0, 2000)) ?? "") &&
      glbProblem(new TextEncoder().encode("<!doctype html><html></html>").buffer as ArrayBuffer) === "not a VRM (no glTF signature)");

  {
    const s = server((u) => (u.endsWith(".gz") ? bytes(gz) : bytes(glb)));
    const r = await fetchAvatarBytes(URL_V, { fetchImpl: s.fetchImpl, gunzip: nodeGunzip });
    check("prefers the packaged gzip copy and hands on the original bytes", r.via === "gzip-copy" && same(r.buffer, glb) && s.calls.length === 1);
  }
  {
    const s = server((u) => (u.endsWith(".gz") ? new Response("nf", { status: 404 }) : bytes(glb)));
    const r = await fetchAvatarBytes(URL_V, { fetchImpl: s.fetchImpl, gunzip: nodeGunzip });
    check("no packaged copy (local dev): the original", r.via === "original" && same(r.buffer, glb));
  }
  {
    // the 2026-12-10 production failure: gzip bytes on the .vrm URL, no header
    const s = server((u) => (u.endsWith(".gz") ? new Response("nf", { status: 404 }) : bytes(gz)));
    const r = await fetchAvatarBytes(URL_V, { fetchImpl: s.fetchImpl, gunzip: nodeGunzip });
    check("gzip bytes on the .vrm URL are decompressed, not parsed as a VRM (the 2026-12-10 failure)",
      r.via === "original-gzip-bytes" && same(r.buffer, glb));
  }
  {
    let n = 0;
    const s = server((u, init) => {
      if (u.endsWith(".gz")) return new Response("nf", { status: 404 });
      n++;
      return init?.cache === "reload" ? bytes(glb) : bytes(glb.slice(0, 1500));
    });
    const r = await fetchAvatarBytes(URL_V, { fetchImpl: s.fetchImpl, gunzip: nodeGunzip });
    check("a cut-off (cached) copy is fetched again bypassing the cache", r.via === "original-reload" && same(r.buffer, glb) && n === 2 &&
      s.calls.at(-1) === `${URL_V}#reload`);
  }
  {
    // a body read that fails part-way (connection dropped) enters the fresh-cache retry
    const s = server((u, init) => {
      if (u.endsWith(".gz")) return new Response("nf", { status: 404 });
      if (init?.cache === "reload") return bytes(glb);
      const body = new ReadableStream<Uint8Array>({
        start(c) {
          c.enqueue(new Uint8Array(glb.slice(0, 1000)));
          c.error(new TypeError("network error"));
        },
      });
      return new Response(body);
    });
    const r = await fetchAvatarBytes(URL_V, { fetchImpl: s.fetchImpl, gunzip: nodeGunzip });
    check("an interrupted body read on the original is fetched again bypassing the cache",
      r.via === "original-reload" && same(r.buffer, glb) && s.calls.at(-1) === `${URL_V}#reload`, s.calls.join(","));
  }
  {
    // corrupted gzip bytes on the original URL (decompression throws) enter the fresh-cache retry
    const s = server((u, init) => {
      if (u.endsWith(".gz")) return new Response("nf", { status: 404 });
      if (init?.cache === "reload") return bytes(glb);
      const broken = Buffer.from(gz);
      broken.fill(0x55, 10, 400);
      return bytes(broken);
    });
    const r = await fetchAvatarBytes(URL_V, { fetchImpl: s.fetchImpl, gunzip: nodeGunzip });
    check("corrupted gzip bytes on the original are fetched again bypassing the cache",
      r.via === "original-reload" && same(r.buffer, glb) && s.calls.at(-1) === `${URL_V}#reload`, s.calls.join(","));
  }
  {
    const s = server((u) => (u.endsWith(".gz") ? bytes(gz.subarray(0, 300)) : bytes(glb)));
    const r = await fetchAvatarBytes(URL_V, { fetchImpl: s.fetchImpl, gunzip: nodeGunzip });
    check("a broken gzip copy falls back to the original", r.via === "original" && same(r.buffer, glb));
  }
  {
    const s = server((u) => (u.endsWith(".gz") ? bytes(gz) : bytes(glb)));
    const r = await fetchAvatarBytes(URL_V, { fetchImpl: s.fetchImpl, gunzip: null });
    check("without DecompressionStream: straight to the original", r.via === "original" && s.calls.length === 1 && s.calls[0] === URL_V);
  }
  {
    const s = server(() => bytes(glb.slice(0, 100)));
    let message = "";
    try {
      await fetchAvatarBytes(URL_V, { fetchImpl: s.fetchImpl, gunzip: nodeGunzip });
    } catch (e) {
      message = e instanceof Error ? e.message : String(e);
    }
    check("when nothing usable arrives it fails with what was wrong (shown on System)",
      /^avatar bytes not usable — .*incomplete: 100 of 4020 bytes/.test(message), message);
  }
  {
    const s = server(() => new Response("denied", { status: 403 }));
    let message = "";
    try {
      await fetchAvatarBytes(URL_V, { fetchImpl: s.fetchImpl, gunzip: nodeGunzip });
    } catch (e) {
      message = e instanceof Error ? e.message : String(e);
    }
    check("HTTP refusals are reported, not retried endlessly", /HTTP 403/.test(message) && s.calls.length === 2, s.calls.join(","));
  }

  const scene = readFileSync(join(process.cwd(), "src/components/presence/avatar-scene.tsx"), "utf8");
  check("the scene loads her VRM through the verified loader (load, preload and cache clear)",
    /useLoader\(VerifiedAvatarLoader, AVATAR_URL,/.test(scene) && /useLoader\.preload\(VerifiedAvatarLoader, AVATAR_URL,/.test(scene) &&
      /useLoader\.clear\(VerifiedAvatarLoader, AVATAR_URL\)/.test(scene) && /fetchAvatarBytes\(url\)/.test(scene) && /this\.parse\(/.test(scene));
  return out;
}

import { NextResponse, type NextRequest } from "next/server";
import { guardApiRequest } from "@/server/edge-auth/guard";
import { coreApiHeaders } from "@/lib/core-api-credentials";
import { proposalBody, sanitizeProposeResponse, sanitizeReview } from "@/server/correction-visibility";

/**
 * Server-side proxy for owner career corrections (Cognitive Integrity CI-5, ADR-0017).
 *
 *   GET  /api/lilith/corrections  -> GET  /os/world/corrections/review     (proposals, applied corrections)
 *   POST /api/lilith/corrections  -> POST /os/world/corrections/proposals  (propose only)
 *
 * The web app can PROPOSE a correction and show its dry run; it can never apply one. Approval is the owner's, with
 * the K-ROOT signer (ADR-0017 D-12): there is deliberately no route to `/os/world/corrections/apply` here. Every
 * response is rebuilt from an allow-list (see correction-visibility); the request body is validated the same way.
 */

export const dynamic = "force-dynamic";

const UPSTREAM_TIMEOUT_MS = 10_000;

function baseUrl() {
  const raw = process.env.LILITH_API_URL;
  return raw ? raw.replace(/\/+$/, "") : null;
}

function noBackend() {
  return NextResponse.json({ error: "LILITH_API_URL is not configured" }, { status: 503 });
}

// The write credential is sent only with the proposal POST; the review GET sends the read credential.
async function forward(method: "GET" | "POST", url: string, body: string | undefined,
                       credentials: Record<string, string>,
                       sanitize: (status: number, text: string) => { status: number; body: string }) {
  try {
    const upstream = await fetch(url, {
      method,
      headers: { "content-type": "application/json", accept: "application/json", ...credentials },
      body,
      cache: "no-store",
      signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
    });
    const safe = sanitize(upstream.status, await upstream.text());
    return new NextResponse(safe.body, {
      status: safe.status,
      headers: { "content-type": "application/json", "cache-control": "no-store" },
    });
  } catch {
    return NextResponse.json({ error: "correction store unreachable" }, { status: 502 });
  }
}

export async function GET(req: NextRequest) {
  const denied = await guardApiRequest(req, { mutating: false });
  if (denied) return denied;
  const base = baseUrl();
  if (!base) return noBackend();
  return forward("GET", `${base}/os/world/corrections/review`, undefined, { ...coreApiHeaders() }, sanitizeReview);
}

export async function POST(req: NextRequest) {
  const denied = await guardApiRequest(req, { mutating: true, json: true });
  if (denied) return denied;
  const base = baseUrl();
  if (!base) return noBackend();
  let raw: unknown;
  try {
    raw = await req.json();
  } catch {
    return NextResponse.json({ error: "invalid JSON body" }, { status: 400 });
  }
  const body = proposalBody(raw);
  if (!body) return NextResponse.json({ error: "INVALID_PROPOSAL" }, { status: 400 });
  return forward("POST", `${base}/os/world/corrections/proposals`, JSON.stringify(body), { ...coreApiHeaders(true) },
                 sanitizeProposeResponse);
}

"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  usePageHidden,
  usePresencePreference,
  useReducedMotion,
  useWebGL,
} from "@/lib/presence";
import { usePresence } from "./presence-engine";
import { PresenceOrb } from "./presence-orb";
import { AvatarPresence } from "./avatar-presence";
import { PresenceErrorBoundary, StaticPresence } from "./presence-fallback";
import { presenceRenderReport } from "@/lib/presence/renderer-report";
import { describeError } from "@/lib/diagnostics";
import {
  PERF_FLOOR_FPS,
  PERF_LOW_WINDOWS,
  PERF_RETRY_DELAYS_MS,
  RENDERER_RETRY_DELAYS_MS,
  createPerfWindowCounter,
} from "@/lib/presence/perf-guard";

// Development-only diagnostics; dropped from production builds (see lib/diagnostics).
const DEV_DIAGNOSTICS = process.env.NODE_ENV !== "production";

/**
 * Resolves *which* presence to draw from the live signal + the runtime
 * capabilities, and guarantees graceful degradation:
 *
 *   preference "off"        → nothing
 *   reduced motion          → the avatar with damped motion; the orb as a still bloom
 *   no WebGL / low perf     → static bloom (breathing), retried with backoff
 *   preference "orb"/"full" → the orb or avatar renderer
 *
 * Any renderer crash is caught and downgraded to the static bloom, recorded
 * with the stage it happened in, and retried a bounded number of times, so
 * the Command Center never goes blank and a transient failure is not final.
 */

/**
 * Frame-rate guard. Samples in 1s windows while `enabled`; latches
 * `degraded` after {@link PERF_LOW_WINDOWS} consecutive windows under
 * {@link PERF_FLOOR_FPS} so we don't oscillate. Time the page spends hidden is
 * never measured: a window that spans a visibility change is discarded and
 * the streak restarts after a short resume grace (see lib/presence/perf-guard).
 * `attempt` re-arms the guard for a recovery attempt.
 */
function usePerfGuard(enabled: boolean, graceMs: number, attempt: number): boolean {
  const [degradedAttempt, setDegradedAttempt] = useState<number | null>(null);
  const degraded = degradedAttempt === attempt;

  useEffect(() => {
    if (!enabled || degraded) return;
    if (typeof window === "undefined") return;

    let raf = 0;
    let stopped = false;
    const counter = createPerfWindowCounter(performance.now(), graceMs);

    const onVisibility = () => counter.visibilityChanged(performance.now(), document.hidden);

    const tick = (now: number) => {
      if (stopped) return;
      const result = counter.frame(now, document.hidden);
      // Every visible measured window is reported (System shows it).
      if (result.fps !== null) presenceRenderReport.setFps(result.fps);
      if (result.degrade) {
        // Dev diagnostic: the guard is degrading the live renderer to the static fallback.
        if (DEV_DIAGNOSTICS) console.warn(
          `[Lilith perf guard] degraded to static — fps≈${result.fps?.toFixed(1)} (< ${PERF_FLOOR_FPS}) for ${PERF_LOW_WINDOWS} windows`,
        );
        setDegradedAttempt(attempt);
        stopped = true;
        return;
      }
      raf = requestAnimationFrame(tick);
    };

    document.addEventListener("visibilitychange", onVisibility);
    raf = requestAnimationFrame(tick);
    return () => {
      stopped = true;
      cancelAnimationFrame(raf);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [enabled, degraded, graceMs, attempt]);

  return degraded;
}

/**
 * Bounded, backed-off retry: while `active`, waits the next delay (only while
 * the page is visible), then calls `retry`. Returns how many retries ran.
 */
function useBackoffRetry(active: boolean, delays: readonly number[], retry: () => void): number {
  const [used, setUsed] = useState(0);
  const hidden = usePageHidden();
  useEffect(() => {
    if (!active || hidden || used >= delays.length) return;
    const t = window.setTimeout(() => {
      setUsed((n) => n + 1);
      presenceRenderReport.countRecovery();
      retry();
    }, delays[used]);
    return () => window.clearTimeout(t);
  }, [active, hidden, used, delays, retry]);
  return used;
}

export function PresenceStage() {
  const { signal, rendererKind } = usePresence();
  const preference = usePresencePreference();
  const reducedMotion = useReducedMotion();
  const webgl = useWebGL();
  const hidden = usePageHidden();

  // Which renderer would we *like* to draw? "orb" preference pins the orb even
  // when an avatar becomes available; "full" follows the engine's rendererKind.
  const kind = preference === "orb" ? "orb" : rendererKind;
  // Reduced motion keeps her: the avatar runs with damped motion (see
  // AvatarPresence `reducedMotion`). The orb is pure motion, so it stays still.
  const liveUnderReducedMotion = kind === "avatar";
  const wantsLive = preference !== "off" && webgl && (!reducedMotion || liveUnderReducedMotion);

  // Frame-rate guard, re-armed for each recovery attempt. Large local avatars
  // need time to download and parse before FPS is a useful signal.
  const [perfAttempt, setPerfAttempt] = useState(0);
  const degraded = usePerfGuard(wantsLive, kind === "avatar" ? 20_000 : 0, perfAttempt);
  const retryPerf = useCallback(() => setPerfAttempt((n) => n + 1), []);
  useBackoffRetry(degraded, PERF_RETRY_DELAYS_MS, retryPerf);

  // Renderer failure: caught by the boundary, recorded with its stage, retried.
  const [failed, setFailed] = useState(false);
  const [boundaryGeneration, setBoundaryGeneration] = useState(0);
  const handleFailure = useCallback((error: unknown) => {
    const stage = presenceRenderReport.getStage() ?? "unknown";
    presenceRenderReport.setFailure(stage, describeError(error));
    setFailed(true);
  }, []);
  const retryRenderer = useCallback(() => {
    const remount = () => {
      presenceRenderReport.setStage("module");
      setFailed(false);
      setBoundaryGeneration((g) => g + 1);
    };
    // A failed VRM download/parse stays in the loader's cache and would be
    // rethrown; clear it then (only then: a good parsed VRM is reused, not
    // downloaded again).
    const atStage = presenceRenderReport.getFailure()?.stage;
    if (atStage !== "loading" && atStage !== "unknown") return remount();
    void import("./avatar-scene")
      .then((m) => m.clearAvatarLoaderCache())
      .catch(() => undefined)
      .finally(remount);
  }, []);
  useBackoffRetry(failed, RENDERER_RETRY_DELAYS_MS, retryRenderer);

  // Report what is actually drawn, and why, for the System workspace.
  useEffect(() => {
    const live = kind === "avatar" ? "avatar" : "orb";
    if (preference === "off") presenceRenderReport.setRendered("off", "preference-off");
    else if (reducedMotion && !liveUnderReducedMotion) presenceRenderReport.setRendered("static", "reduced-motion");
    else if (!webgl) presenceRenderReport.setRendered("static", "no-webgl");
    else if (degraded) presenceRenderReport.setRendered("static", "performance");
    else if (failed) presenceRenderReport.setRendered("static", "error");
    else presenceRenderReport.setRendered(live, "live");
  }, [preference, reducedMotion, liveUnderReducedMotion, webgl, degraded, failed, kind]);

  let content: React.ReactNode;
  if (preference === "off") {
    content = null;
  } else if (reducedMotion && !liveUnderReducedMotion) {
    content = <StaticPresence animate={false} />;
  } else if (!webgl || degraded) {
    content = <StaticPresence animate={!reducedMotion} />;
  } else if (kind === "avatar") {
    content = <AvatarPresence key={perfAttempt} signal={signal} paused={hidden} reducedMotion={reducedMotion} />;
  } else if (kind === "orb") {
    content = <PresenceOrb signal={signal} paused={hidden} />;
  } else {
    // edge/voice renderers land in later phases; orb is the safe default.
    content = <PresenceOrb signal={signal} paused={hidden} />;
  }

  return (
    <div
      className="relative h-full w-full"
      data-presence-renderer={preference === "off" ? "off" : kind}
      data-presence-activity={signal.activity}
    >
      <PresenceErrorBoundary
        key={boundaryGeneration}
        fallback={<StaticPresence animate={!reducedMotion} />}
        onFailure={handleFailure}
      >
        {content}
      </PresenceErrorBoundary>
    </div>
  );
}

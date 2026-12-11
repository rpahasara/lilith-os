/**
 * Headless regression test for presence rendering reliability:
 *
 *   - the frame-rate guard keeps its rule (two 1s windows under 20 fps after
 *     the startup grace) but never measures time the page is hidden, does not
 *     judge the seconds right after returning, and discards stalled windows;
 *   - degradation and renderer failures are retried, bounded and backed off;
 *   - a renderer failure is recorded with the stage it happened in and a
 *     sanitized detail, and System shows both;
 *   - a lost WebGL context that cannot be restored is a reported failure, not
 *     an empty canvas reported as live, and recovery waits for visibility;
 *   - reduced motion keeps the full avatar with damped motion;
 *   - the WebGL probe releases its context.
 *
 * Pure logic is exercised directly; wiring is checked in source. Run by
 * `npm run test:core`.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import {
  PERF_RETRY_DELAYS_MS,
  RENDERER_RETRY_DELAYS_MS,
  RESUME_GRACE_MS,
  createPerfWindowCounter,
} from "@/lib/presence/perf-guard";
import { presenceRenderReport } from "@/lib/presence/renderer-report";
import { failureLine, presenceLine, recoveryLine } from "@/components/system/system-workspace";
import { describeError } from "@/lib/diagnostics";

interface Result {
  name: string;
  pass: boolean;
  detail?: string;
}

const root = process.cwd();
const read = (...path: string[]) => readFileSync(join(root, ...path), "utf8");

/** Drive the counter at a steady fps from `from` for `ms`; returns whether it degraded and the last time. */
function run(counter: ReturnType<typeof createPerfWindowCounter>, from: number, ms: number, fps: number) {
  const step = 1000 / fps;
  let t = from;
  let degraded = false;
  const judged: number[] = [];
  while (t < from + ms) {
    t += step;
    const r = counter.frame(t, false);
    if (r.judged && r.fps !== null) judged.push(r.fps);
    if (r.degrade) {
      degraded = true;
      break;
    }
  }
  return { degraded, t, judged };
}

export function runPresenceRecoverySelfTest(): Result[] {
  const out: Result[] = [];
  const check = (name: string, pass: boolean, detail?: string) =>
    out.push({ name: `presence-recovery: ${name}`, pass, detail });

  /* the guard's rule is unchanged ---------------------------------------------------- */
  {
    const c = createPerfWindowCounter(0, 20_000);
    const r = run(c, 0, 19_000, 10);
    check("no judgement during the startup grace", !r.degraded && r.judged.length === 0);
  }
  {
    const c = createPerfWindowCounter(0, 0);
    const r = run(c, 0, 10_000, 12);
    check("two low windows still degrade", r.degraded && r.judged.length === 2, `judged ${r.judged.length}`);
  }
  {
    const c = createPerfWindowCounter(0, 0);
    const r = run(c, 0, 20_000, 30);
    check("a steady 30 fps never degrades", !r.degraded);
  }
  {
    // low, good, low, good… never two in a row
    const c = createPerfWindowCounter(0, 0);
    let t = 0;
    let degraded = false;
    for (let i = 0; i < 10 && !degraded; i++) {
      const fps = i % 2 === 0 ? 10 : 50;
      const r = run(c, t, 1000, fps);
      degraded = r.degraded;
      t = r.t;
    }
    check("alternating low/good windows do not degrade", !degraded);
  }

  /* hidden time is never measured ---------------------------------------------------- */
  {
    // The old guard: one 60 fps window, then the page is hidden for 30s (no
    // frames at all), then one slow second on return = two strikes.
    const c = createPerfWindowCounter(0, 0);
    let r = run(c, 0, 1500, 60);
    c.visibilityChanged(r.t, true);
    const back = r.t + 30_000;
    c.visibilityChanged(back, false);
    r = run(c, back, 1500, 12); // GPU re-upload: one slow second, then…
    const after = run(c, r.t, 5000, 60);
    check("returning from a hidden page is not a low window", !r.degraded && !after.degraded);
    check("the seconds right after returning are not judged", r.judged.length === 0, `judged ${r.judged.length}`);
  }
  {
    // Frames stop without a visibility event (screen lock on some browsers).
    const c = createPerfWindowCounter(0, 0);
    const a = run(c, 0, 1200, 60);
    const resumed = c.frame(a.t + 45_000, false);
    const r = run(c, a.t + 45_000, 1500, 12);
    check("a stalled window is discarded, not counted", resumed.fps === null && !resumed.degrade && !r.degraded);
  }
  {
    // Genuinely slow while visible, after the resume grace: still degrades.
    const c = createPerfWindowCounter(0, 0);
    c.visibilityChanged(0, true);
    c.visibilityChanged(10_000, false);
    const r = run(c, 10_000, RESUME_GRACE_MS + 4000, 10);
    check("sustained low fps after returning still degrades", r.degraded);
  }
  {
    const c = createPerfWindowCounter(0, 0);
    const r = c.frame(500, true);
    check("frames while hidden report nothing", r.fps === null && !r.judged && !r.degrade);
  }

  /* bounded, backed-off recovery ------------------------------------------------------ */
  const increasing = (d: readonly number[]) => d.every((v, i) => i === 0 || v > d[i - 1]);
  check("frame-rate recovery is bounded and backs off",
    PERF_RETRY_DELAYS_MS.length === 3 && increasing(PERF_RETRY_DELAYS_MS) && PERF_RETRY_DELAYS_MS[0] >= 10_000);
  check("renderer-error recovery is bounded and backs off",
    RENDERER_RETRY_DELAYS_MS.length === 3 && increasing(RENDERER_RETRY_DELAYS_MS));
  const stage = read("src", "components", "presence", "presence-stage.tsx");
  check("retries wait while the page is hidden", /if \(!active \|\| hidden \|\| used >= delays\.length\) return;/.test(stage));
  check("a retry remounts the boundary and the guard",
    /key=\{boundaryGeneration\}/.test(stage) && /<AvatarPresence key=\{perfAttempt\}/.test(stage) && /usePerfGuard\(wantsLive, kind === "avatar" \? 20_000 : 0, perfAttempt\)/.test(stage));
  check("only a loading failure re-downloads the model",
    /atStage !== "loading" && atStage !== "unknown"\) return remount\(\)/.test(stage) && /clearAvatarLoaderCache/.test(stage));

  /* failures say what failed ---------------------------------------------------------- */
  presenceRenderReport.reset();
  presenceRenderReport.setRendered("avatar", "live");
  presenceRenderReport.setStage("loading");
  const err = new RangeError("Array buffer allocation failed");
  presenceRenderReport.setFailure(presenceRenderReport.getStage() ?? "unknown", describeError(err));
  presenceRenderReport.setRendered("static", "error");
  const rep = presenceRenderReport.get();
  check("a failure keeps its stage and sanitized detail",
    rep?.failure?.stage === "loading" && rep.failure.detail === "RangeError: Array buffer allocation failed" && rep.reason === "error");
  check("System names the failing stage",
    failureLine(rep) === "Failed while downloading or reading her model: RangeError: Array buffer allocation failed", failureLine(rep) ?? "null");
  check("System still says the renderer failed", presenceLine(rep).text === "Still image: the renderer failed");
  presenceRenderReport.countContextLoss();
  presenceRenderReport.countRecovery();
  presenceRenderReport.setRendered("avatar", "live");
  const back = presenceRenderReport.get();
  check("the last failure stays visible after she recovers", back?.failure?.stage === "loading" && back.reason === "live");
  check("recoveries and context losses are counted", recoveryLine(back) === "1 graphics context loss · 1 automatic retry", recoveryLine(back) ?? "null");
  const long = describeError(new Error("x".repeat(500)));
  check("failure detail stays truncated", long.length <= 160);
  presenceRenderReport.reset();
  check("no failure, no problem line", failureLine(presenceRenderReport.get()) === null && recoveryLine(null) === null);

  /* graphics recovery ------------------------------------------------------------------ */
  const scene = read("src", "components", "presence", "avatar-scene.tsx");
  check("context recovery waits for the page to be visible",
    /if \(document\.hidden\) waitUntilVisible\(startGrace\);/.test(scene) && /document\.addEventListener\("visibilitychange", onChange\)/.test(scene));
  check("an unrestorable context is a reported failure",
    /setGraphicsFailure\(/.test(scene) && /presenceRenderReport\.setStage\("graphics-recovery"\);\s*throw graphicsFailure;/.test(scene) && !/leaving static fallback/.test(scene));
  check("the remount budget is unchanged", /const MAX_CONTEXT_REMOUNTS = 3;/.test(scene) && /event\.preventDefault\(\);/.test(scene));
  check("context losses are counted", /presenceRenderReport\.countContextLoss\(\);/.test(scene));
  check("a disposed (unmounted) canvas's loss is ignored",
    /if \(liveCanvasRef\.current !== canvasEl \|\| !canvasEl\.isConnected\) return;/.test(scene) && /detachCanvasRef\.current\?\.\(\);/.test(scene));
  check("a renderer that cannot be created enters recovery",
    /gl=\{createRenderer\}/.test(scene) && /return new THREE\.WebGLRenderer\(defaults\);/.test(scene) && /recoverContext\(describeError\(error\)\);/.test(scene));
  check("a context lost before its listeners is still handled",
    /if \(state\.gl\.getContext\(\)\.isContextLost\(\)\) onLost\(/.test(scene));
  check("the renderer marks each stage",
    ['setStage("context")', 'setStage("loading")', 'setStage("initialising")', 'setStage("rendering")'].every((s) => scene.includes(s)) &&
      /setStage\("module"\)/.test(read("src", "components", "presence", "avatar-presence.tsx")));
  check("the VRM and its URL are unchanged",
    /public\/assets\/avatars\/Hsin_FINAL_EXPORT_WORKING_FIXED\.vrm|\/assets\/avatars\/Hsin_FINAL_EXPORT_WORKING_FIXED\.vrm/.test(scene) &&
      /`\/avatar\/hsin-\$\{process\.env\.NEXT_PUBLIC_HSIN_AVATAR_VERSION\}\.vrm`/.test(scene));

  /* reduced motion keeps her ------------------------------------------------------------ */
  check("reduced motion draws the avatar",
    /const liveUnderReducedMotion = kind === "avatar";/.test(stage) &&
      /<AvatarPresence key=\{perfAttempt\} signal=\{signal\} paused=\{hidden\} reducedMotion=\{reducedMotion\} \/>/.test(stage));
  const presence = read("src", "components", "presence", "avatar-presence.tsx");
  check("reduced motion damps motion only",
    /orchestratorEnabled=\{orchestratorEnabled && !reducedMotion\}/.test(presence) &&
      /reducedMotion \? headAttentionStrength \* REDUCED_MOTION_HEAD_ATTENTION : headAttentionStrength/.test(presence) &&
      /REDUCED_MOTION_HEAD_ATTENTION = 0\.5;/.test(presence) &&
      // blink, eyes, expressions and lip-sync keep their own props untouched
      /autoBlinkEnabled=\{autoBlinkEnabled\}/.test(presence) && /lookAtEnabled=\{lookAtEnabled\}/.test(presence) && /speechPlayback=\{speechPlayback\}/.test(presence));

  /* the probe releases its context -------------------------------------------------------- */
  check("the WebGL probe releases its context",
    /getExtension\("WEBGL_lose_context"\)\?\.loseContext\(\)/.test(read("src", "lib", "presence", "capabilities.ts")));

  return out;
}

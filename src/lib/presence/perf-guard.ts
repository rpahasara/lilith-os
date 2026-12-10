/**
 * The presence frame-rate guard's measurement, as a pure counter (no DOM, no
 * timers) so its rules can be tested without a browser. presence-stage drives
 * it from requestAnimationFrame and the page's visibility.
 *
 * The rule is unchanged: two consecutive one-second windows under 20 fps,
 * after the startup grace, degrade the live renderer to the still image.
 *
 * What is fixed: time the page is not on screen is never measured. Browsers
 * stop animation frames while a tab is hidden or the phone is locked, so the
 * first window after returning used to span the whole absence and read close
 * to 0 fps; one slow second while the GPU re-uploads her textures then made
 * the second strike, and she was gone until reload. Now any visibility change
 * discards the open window and clears the streak, the first seconds after
 * returning are not judged, and a window that stretched far past a second
 * (frames stopped without a visibility event) is discarded the same way.
 */

export const PERF_FLOOR_FPS = 20;
export const PERF_LOW_WINDOWS = 2;
export const PERF_WINDOW_MS = 1000;
/** Not judged after the page becomes visible again (textures re-upload, the context may be restored). */
export const RESUME_GRACE_MS = 3000;
/** A window this long means frames stopped (not slow rendering): discard it like a visibility change. */
export const STALLED_WINDOW_MS = 5000;

/**
 * Recovery after the guard degrades: the live renderer is tried again after
 * each delay (only while the page is visible). After the last one the still
 * image stays until reload, as before.
 */
export const PERF_RETRY_DELAYS_MS: readonly number[] = [30_000, 120_000, 300_000];
/** Recovery after a renderer error (download, parse, context creation, lost context). */
export const RENDERER_RETRY_DELAYS_MS: readonly number[] = [5_000, 30_000, 120_000];

export interface PerfFrameResult {
  /** fps of a window that just closed while visible, else null. */
  fps: number | null;
  /** The window that just closed counted toward degrading. */
  judged: boolean;
  /** Degrade now. */
  degrade: boolean;
}

export function createPerfWindowCounter(start: number, startupGraceMs: number) {
  let windowStart = start;
  let frames = 0;
  let lowStreak = 0;
  let notJudgedBefore = start + startupGraceMs;

  function restart(now: number, graceMs: number) {
    windowStart = now;
    frames = 0;
    lowStreak = 0;
    notJudgedBefore = Math.max(notJudgedBefore, now + graceMs);
  }

  return {
    /** A visibility change: never measure across it. */
    visibilityChanged(now: number, hidden: boolean): void {
      restart(now, hidden ? 0 : RESUME_GRACE_MS);
    },

    /** One animation frame. */
    frame(now: number, hidden: boolean): PerfFrameResult {
      if (hidden) {
        restart(now, RESUME_GRACE_MS);
        return { fps: null, judged: false, degrade: false };
      }
      frames += 1;
      const elapsed = now - windowStart;
      if (elapsed < PERF_WINDOW_MS) return { fps: null, judged: false, degrade: false };
      if (elapsed >= STALLED_WINDOW_MS) {
        restart(now, RESUME_GRACE_MS);
        return { fps: null, judged: false, degrade: false };
      }
      const fps = (frames * 1000) / elapsed;
      const judged = windowStart >= notJudgedBefore;
      windowStart = now;
      frames = 0;
      if (!judged) return { fps, judged, degrade: false };
      if (fps < PERF_FLOOR_FPS) {
        lowStreak += 1;
        return { fps, judged, degrade: lowStreak >= PERF_LOW_WINDOWS };
      }
      lowStreak = 0;
      return { fps, judged, degrade: false };
    },
  };
}

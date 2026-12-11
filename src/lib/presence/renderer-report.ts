/**
 * What Lilith's presence actually rendered, as measured by the presence stage
 * on the Command Center, for anything else that wants to tell the truth about it
 * (the System workspace).
 *
 * The stage writes here when it decides what to draw (and why) and after each
 * one-second frame-rate window it already measures for its performance guard.
 * Nothing else writes, and nothing here is assumed: until the stage has rendered
 * in this tab, there is no report. A plain module store, not React state, so the
 * stage never re-renders for it.
 */

export type RenderedPresence = "avatar" | "orb" | "static" | "off";

/** Why the stage drew what it drew. */
export type PresenceRenderReason =
  | "live" // the chosen renderer is mounted
  | "preference-off" // the owner turned presence off
  | "reduced-motion" // the device asks for reduced motion: still image
  | "no-webgl" // this browser cannot create a WebGL context
  | "performance" // frame rate stayed under the guard's floor: still image until reload
  | "error"; // the renderer threw: still image

export interface PresenceRenderReport {
  rendered: RenderedPresence;
  reason: PresenceRenderReason;
  /** Frames per second over the last measured one-second window, while live. */
  fps: number | null;
  /** When the stage last reported (ISO). */
  at: string;
  /** How far the avatar renderer got in this tab (null until it starts). */
  stage: AvatarRenderStage | null;
  /** The last renderer failure in this tab, kept after a recovery so it stays visible. */
  failure: PresenceFailure | null;
  /** Automatic recovery attempts made in this tab (renderer errors, frame rate, graphics). */
  recoveries: number;
  /** WebGL context losses seen in this tab. */
  contextLosses: number;
}

/**
 * Where the avatar renderer is, in order. A failure records the stage it
 * happened in, so "the renderer failed" says what failed:
 * - module: downloading the avatar renderer's code
 * - context: creating the WebGL context
 * - loading: downloading and parsing the VRM (textures included)
 * - initialising: building her rig, expressions and animation from the VRM
 * - rendering: drawing frames
 * - graphics-recovery: the WebGL context was lost and could not be restored
 */
export type AvatarRenderStage = "module" | "context" | "loading" | "initialising" | "rendering" | "graphics-recovery";

export interface PresenceFailure {
  stage: AvatarRenderStage | "unknown";
  /** Sanitized `Name: message` (lib/diagnostics describeError), never a stack or object. */
  detail: string;
  at: string;
}

let current: PresenceRenderReport | null = null;
// Kept apart from `current` so they survive renderer switches and arrive before the first setRendered.
let stage: AvatarRenderStage | null = null;
let failure: PresenceFailure | null = null;
let recoveries = 0;
let contextLosses = 0;

function snapshot(base: Omit<PresenceRenderReport, "stage" | "failure" | "recoveries" | "contextLosses">): PresenceRenderReport {
  return { ...base, stage, failure, recoveries, contextLosses };
}
const listeners = new Set<() => void>();

function emit() {
  for (const l of listeners) l();
}

export const presenceRenderReport = {
  get: (): PresenceRenderReport | null => current,
  getServer: (): PresenceRenderReport | null => null,
  subscribe(listener: () => void): () => void {
    listeners.add(listener);
    return () => listeners.delete(listener);
  },
  /** What the stage is drawing now, and why. Keeps the last fps while still live. */
  setRendered(rendered: RenderedPresence, reason: PresenceRenderReason, now = new Date()): void {
    const keepFps = reason === "live" && current?.reason === "live" && current.rendered === rendered;
    if (current && current.rendered === rendered && current.reason === reason) return;
    current = snapshot({ rendered, reason, fps: keepFps ? current!.fps : null, at: now.toISOString() });
    emit();
  },
  /** One measured window from the stage's frame-rate guard. */
  setFps(fps: number, now = new Date()): void {
    if (!current || current.reason !== "live" || !Number.isFinite(fps)) return;
    current = { ...current, fps: Math.round(fps), at: now.toISOString() };
    emit();
  },
  /**
   * The avatar renderer reached a stage. Safe to call while React renders (the
   * renderer marks stages where a throw would happen): the value is recorded at
   * once, listeners are told after the current task.
   */
  setStage(next: AvatarRenderStage): void {
    if (stage === next) return;
    stage = next;
    if (current) current = { ...current, stage };
    queueMicrotask(emit);
  },
  /** Where the renderer is now (for attributing a failure to its stage). */
  getStage: (): AvatarRenderStage | null => stage,
  /** The last recorded failure, if any. */
  getFailure: (): PresenceFailure | null => failure,
  /** Record a failure with its stage and an already-sanitized detail. */
  setFailure(atStage: AvatarRenderStage | "unknown", detail: string, now = new Date()): void {
    failure = { stage: atStage, detail, at: now.toISOString() };
    if (current) current = { ...current, failure };
    emit();
  },
  /** One automatic recovery attempt. */
  countRecovery(): void {
    recoveries += 1;
    if (current) current = { ...current, recoveries };
    emit();
  },
  /** One WebGL context loss. */
  countContextLoss(): void {
    contextLosses += 1;
    if (current) current = { ...current, contextLosses };
    emit();
  },
  /** Tests only. */
  reset(): void {
    current = null;
    stage = null;
    failure = null;
    recoveries = 0;
    contextLosses = 0;
    emit();
  },
};

/**
 * Headless runner for the Cognitive Core self-test (all slices, incl. Slice 4
 * approval-gated write), the memory projection self-test (FM-09) and the
 * owner-protected recording self-test (F5). Bundles
 * the TypeScript with esbuild (resolving the `@/` path alias) and runs it under
 * Node â€” no browser, no live backend (the transport + task/draft stores are all
 * in-memory fakes).
 *
 *   node scripts/run-core-self-test.mjs
 *
 * Exits non-zero if any scenario fails.
 */
import { build } from "esbuild";
import { pathToFileURL } from "node:url";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

const root = resolve(process.cwd());
const out = join(mkdtempSync(join(tmpdir(), "lilith-selftest-")), "bundle.mjs");

await build({
  stdin: {
    contents: `
      import { runCoreSelfTest } from "@/lib/command/core/self-test";
      import { runMemorySelfTest } from "@/lib/memory/self-test";
      import { runArchiveSelfTest } from "@/lib/memory/archive-self-test";
      import { runExplorerSelfTest } from "@/lib/memory/explorer-self-test";
      import { runAtlasPreviewSelfTest } from "@/lib/memory/atlas/preview-self-test";
      import { runAtlasRealSelfTest } from "@/lib/memory/atlas/real-self-test";
      import { runConversationSelfTest } from "@/lib/conversation/self-test";
      import { runShellHealthSelfTest } from "@/lib/system/self-test";
      import { runControlsSelfTest } from "@/lib/ui/controls-self-test";
      import { runShellSelfTest } from "@/lib/ui/shell-self-test";
      import { runWorkspaceP16SelfTest } from "@/lib/ui/workspace-p16-self-test";
      import { runMotionP17SelfTest } from "@/lib/ui/motion-p17-self-test";
      import { runMobileOverflowSelfTest } from "@/lib/ui/mobile-overflow-self-test";
      import { runMobileNavP18SelfTest } from "@/lib/ui/mobile-nav-p18-self-test";
      import { runBeliefsP19SelfTest } from "@/lib/world/beliefs-p19-self-test";
      import { runSystemP19bSelfTest } from "@/lib/system/system-p19b-self-test";
      import { runAutomationsStatusSelfTest } from "@/lib/automations/automations-status-self-test";
      import { runFoundationsSelfTest } from "@/lib/ui/foundations-self-test";
      import { runGlobalSurfaceSelfTest } from "@/lib/command/global-surface-self-test";
      import { runShellPresenceSelfTest } from "@/lib/presence/shell-presence-self-test";
      import { runHomeSelfTest } from "@/lib/home/self-test";
      import { runTurnSelfTest } from "@/lib/conversation/turn-self-test";
      import { runVoiceSelfTest } from "@/lib/voice/voice-self-test";
      import { runDiagnosticsSelfTest } from "@/lib/diagnostics-self-test";
      import { runDataModeSelfTest } from "@/lib/data-mode-self-test";
      import { runEdgeAuthSelfTest } from "@/server/edge-auth/self-test";
      import { runWebHostingSelfTest } from "@/server/web-hosting/self-test";
      import { runCorrectionsSelfTest } from "@/lib/corrections/corrections-self-test";
      import { runPresenceRecoverySelfTest } from "@/lib/presence/presence-recovery-self-test";
      import { runAvatarBytesSelfTest } from "@/lib/presence/avatar-bytes-self-test";
      const results = [...(await runCoreSelfTest()), ...runMemorySelfTest(), ...(await runArchiveSelfTest()), ...runExplorerSelfTest(), ...runAtlasPreviewSelfTest(), ...(await runAtlasRealSelfTest()), ...(await runConversationSelfTest()),
                       ...(await runShellHealthSelfTest()), ...runControlsSelfTest(), ...runShellSelfTest(), ...runWorkspaceP16SelfTest(), ...runMotionP17SelfTest(), ...runMobileOverflowSelfTest(), ...runMobileNavP18SelfTest(), ...(await runBeliefsP19SelfTest()), ...(await runSystemP19bSelfTest()), ...(await runAutomationsStatusSelfTest()), ...runFoundationsSelfTest(), ...runGlobalSurfaceSelfTest(), ...runShellPresenceSelfTest(), ...runHomeSelfTest(), ...(await runTurnSelfTest()), ...(await runVoiceSelfTest()), ...runDiagnosticsSelfTest(), ...(await runDataModeSelfTest()), ...(await runEdgeAuthSelfTest()), ...(await runWebHostingSelfTest()), ...runCorrectionsSelfTest(), ...runPresenceRecoverySelfTest(), ...(await runAvatarBytesSelfTest())];
      const failed = results.filter((r) => !r.pass);
      for (const r of results) {
        console.log((r.pass ? "PASS" : "FAIL").padEnd(5) + r.name.padEnd(38) + (r.detail ?? ""));
      }
      console.log("\\n" + (results.length - failed.length) + "/" + results.length + " passed");
      if (failed.length) {
        console.log("FAILURES: " + failed.map((f) => f.name).join(", "));
      }
      globalThis.__lilithExit = failed.length ? 1 : 0;
    `,
    resolveDir: root,
    loader: "ts",
    sourcefile: "self-test-entry.ts",
  },
  bundle: true,
  platform: "node",
  format: "esm",
  target: "node18",
  alias: {
    "@": join(root, "src"),
    "next/server": join(root, "scripts", "self-test-next-server-shim.mjs"),
    // No App Router in Node: UI tests server-render shell components.
    "next/navigation": join(root, "scripts", "test-stubs", "next-navigation.ts"),
    "next/link": join(root, "scripts", "test-stubs", "next-link.tsx"),
  },
  // UI tests server-render real components with react-dom/server, which
  // needs JSX and Node built-ins (give the ESM bundle a real require).
  jsx: "automatic",
  banner: { js: 'import { createRequire as __lilithCreateRequire } from "node:module"; const require = __lilithCreateRequire(import.meta.url);' },
  outfile: out,
  logLevel: "warning",
});

await import(pathToFileURL(out).href);
process.exit(globalThis.__lilithExit ?? 0);

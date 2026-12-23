import { spawnSync } from "node:child_process";
import fs from "node:fs";
import { createRequire } from "node:module";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const extRoot = path.resolve(__dirname, "..");
const require = createRequire(import.meta.url);

function runStep(label, args, cwd = extRoot) {
  const result = spawnSync(process.execPath, args, {
    cwd,
    stdio: "inherit",
    env: process.env,
  });
  if (result.error) {
    throw new Error(`${label} failed to launch: ${result.error.message}`);
  }
  if (result.status !== 0) {
    throw new Error(`${label} exited with code ${result.status ?? "null"}`);
  }
}

async function main() {
  const tscBin = require.resolve("typescript/bin/tsc", { paths: [extRoot] });
  console.log("[run_tests] Typechecking tests with tsconfig.test.json...");
  runStep("tsc --noEmit", [tscBin, "-p", "tsconfig.test.json", "--noEmit"]);

  const esbuild = require(require.resolve("esbuild", { paths: [extRoot] }));
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "jlceda-bridge-test-"));
  const outFile = path.join(tmpDir, "bridge.test.cjs");

  try {
    console.log(`[run_tests] Bundling tests/bridge.test.ts -> ${outFile}`);
    await esbuild.build({
      entryPoints: [path.join(extRoot, "tests", "bridge.test.ts")],
      bundle: true,
      platform: "node",
      format: "cjs",
      target: "node20",
      outfile: outFile,
      sourcemap: "inline",
    });

    console.log("[run_tests] Executing node --test...");
    runStep("node --test", ["--test", outFile]);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error(`[run_tests] ERROR: ${err instanceof Error ? err.message : String(err)}`);
  process.exit(1);
});

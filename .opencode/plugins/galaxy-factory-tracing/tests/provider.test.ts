/**
 * Real packages, no network: another tracer provider in the same process must
 * not swallow our traces, and a refused export must be noticed. Runs in plain
 * node because the provider is global to the process.
 */
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

import { expect, it } from "vitest";

const SCRIPT = `
import http from "node:http";
const p = await import(process.argv[1]);
const { NodeSDK } = (await import("@opentelemetry/sdk-node")).default;
const older = new NodeSDK({ spanProcessors: [] });
older.start();
await older.shutdown();
for (const status of [200, 401]) {
  let requests = 0;
  const server = http.createServer((req, res) => { requests += 1; req.resume(); res.statusCode = status; res.end("{}"); });
  await new Promise((done) => server.listen(0, "127.0.0.1", done));
  const processor = new p.LangfuseSpanProcessor({ publicKey: "pk-lf-t", secretKey: "sk-lf-t", baseUrl: "http://127.0.0.1:" + server.address().port });
  p.setLangfuseTracerProvider(new p.BasicTracerProvider({ spanProcessors: [processor] }));
  p.startObservation("run").end();
  const outcome = await processor.forceFlush().then(() => "accepted", () => "refused");
  console.log(status, outcome, requests > 0);
}
process.exit(0);
`;

it("traces arrive although an older provider was registered first, and a refusal is noticed", () => {
  const dir = fileURLToPath(new URL("..", import.meta.url));
  const proc = spawnSync(process.execPath, ["--input-type=module", "-e", SCRIPT, `${dir}/packages.ts`], { cwd: dir, encoding: "utf8", timeout: 60_000 });
  expect(proc.stdout).toContain("200 accepted true");
  expect(proc.stdout).toContain("401 refused true");
});

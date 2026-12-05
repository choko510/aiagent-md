// Synthetic-only compatibility fixture. Run with Docker --network none.
// This is not the Typesafe service, an egress bridge, or production code.
import { createServer } from "node:http";
import { spawn } from "node:child_process";
import { writeFileSync } from "node:fs";

const server = createServer((req, res) => {
  if (req.method !== "POST" || req.url !== "/v1/systemone" || req.headers.authorization !== "Bearer fixture-key") {
    res.writeHead(403).end();
    return;
  }
  let body = "";
  req.setEncoding("utf8");
  req.on("data", (chunk) => {
    body += chunk;
    if (body.length > 1_000_000) req.destroy();
  });
  req.on("end", () => {
    if (process.env.NTLINT_FIXTURE_FAIL === "1") {
      res.writeHead(401).end("fixture rejection");
      return;
    }
    try {
      const request = JSON.parse(body);
      if (!request.questions || typeof request.questions !== "object" || Array.isArray(request.questions)) {
        res.writeHead(400).end();
        return;
      }
      if (process.env.NTLINT_FIXTURE_SHAPE === "1") {
        const question = Object.values(request.questions)[0];
        process.stderr.write(JSON.stringify({
          top: Object.keys(request).sort(), question: Object.keys(question).sort(),
          instructions: Object.keys(question.instructions).sort(), facts: Object.keys(question.instructions.facts).sort(),
        }) + "\n");
      }
      if (process.env.NTLINT_FIXTURE_CAPTURE === "1") {
        writeFileSync("/capture/request.json", body, { mode: 0o600 });
      }
      const answers = Object.fromEntries(Object.keys(request.questions).map((id) => [id, { type: "noul", noul: 0.99 }]));
      res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify({ answers, usage: { input_tokens: 100 } }));
    } catch {
      res.writeHead(400).end();
    }
  });
});

server.listen(0, "127.0.0.1", () => {
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("fixture server unavailable");
  const target = process.env.NTLINT_FIXTURE_TARGET === "a.py" ? "a.py" : "test_sample.py";
  const arm = process.env.NTLINT_FIXTURE_ARM === "file" ? "file" : "bare";
  const child = spawn(process.execPath, [
    "--openssl-config=/dev/null", "/usr/local/lib/aiagent-ntlint/node_modules/noul-testlint/dist/main.mjs",
    "check", target, "--arm", arm, "--cache", "none",
  ], {
    cwd: "/synthetic",
    env: { PATH: "/usr/local/bin:/usr/bin:/bin", HOME: "/tmp", TYPESAFE_API_KEY: "fixture-key", TYPESAFE_BASE_URL: `http://127.0.0.1:${address.port}` },
    stdio: ["ignore", "pipe", "pipe"],
  });
  child.stdout.pipe(process.stdout);
  child.stderr.pipe(process.stderr);
  child.on("error", () => { process.exitCode = 2; server.close(); });
  child.on("close", (code) => { process.exitCode = code ?? 2; server.close(); });
});

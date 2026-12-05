// Cell-only wrapper for the pinned CLI. The inherited descriptor is supplied
// by a trusted Supervisor; no real credential or network route enters the Cell.
import { Socket } from "node:net";
import { pathToFileURL } from "node:url";

const cli = "/usr/local/lib/aiagent-ntlint/node_modules/noul-testlint/dist/main.mjs";
const rawFd = process.env.AIAGENT_NTLINT_BRIDGE_FD ?? "";
delete process.env.AIAGENT_NTLINT_BRIDGE_FD;
delete process.env.TYPESAFE_BASE_URL;
delete process.env.TYPESAFEAI_BASE_URL;
delete process.env.TYPESAFEAI_API_KEY;
process.env.TYPESAFE_API_KEY = "sandbox-bridge-placeholder";

if (!/^(?:[3-9]|[1-9][0-9]{1,5})$/.test(rawFd)) process.exit(2);
const socket = new Socket({ fd: Number(rawFd), readable: true, writable: true });
const iterator = socket[Symbol.asyncIterator]();
const maxBytes = 1_048_576;
let buffered = Buffer.alloc(0);
let terminal = false;
let busy = false;

async function readExactly(size) {
  while (buffered.length < size) {
    const next = await iterator.next();
    if (next.done || !Buffer.isBuffer(next.value)) throw new Error("bridge closed");
    buffered = Buffer.concat([buffered, next.value]);
    if (buffered.length > maxBytes + 5) throw new Error("bridge frame oversized");
  }
  const result = buffered.subarray(0, size);
  buffered = buffered.subarray(size);
  return result;
}

function failClosed() {
  terminal = true;
  socket.destroy();
  // 400 without max_tokens_exceeded is non-retryable in ntlint 0.1.1.
  return new Response("bridge unavailable", { status: 400 });
}

globalThis.fetch = async (url, init) => {
  if (terminal || busy) return failClosed();
  busy = true;
  try {
    if (String(url) !== "https://api.typesafe.ai/v1/systemone" || init?.method !== "POST" || typeof init.body !== "string") {
      return failClosed();
    }
    const body = Buffer.from(init.body, "utf8");
    if (body.length < 1 || body.length > maxBytes) return failClosed();
    const header = Buffer.alloc(4);
    header.writeUInt32BE(body.length);
    socket.write(Buffer.concat([header, body]));
    const responseSize = (await readExactly(4)).readUInt32BE();
    if (responseSize < 1 || responseSize > maxBytes + 1) return failClosed();
    const frame = await readExactly(responseSize);
    if (frame[0] !== 0 || buffered.length !== 0) return failClosed();
    return new Response(frame.subarray(1), { status: 200, headers: { "content-type": "application/json" } });
  } catch {
    return failClosed();
  } finally {
    busy = false;
  }
};

process.argv[1] = cli;
await import(pathToFileURL(cli).href);
socket.destroy();

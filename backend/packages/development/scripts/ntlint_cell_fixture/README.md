# Disposable ntlint dry-run fixture

This fixture pins `noul-testlint` 0.1.1 and its transitive npm archives in
`package-lock.json` (integrity hashes). It is a local smoke test, not an
execution adapter, authenticated source projection, production Cell image, or
network isolation proof. Do not use it with private source.

With Node.js >=24 and npm available, from this directory:

```sh
npm ci --ignore-scripts --no-audit --no-fund
node node_modules/noul-testlint/dist/main.mjs check sample/test_sample.py --dry-run --arm bare --cache none
```

The bundled sample is synthetic. `--dry-run` makes no provider request, outputs
human-readable estimates rather than JSONL, and does not establish a hard cost
or token ceiling. The scan command is deliberately absent: the upstream client
uses Typesafe's `/v1/systemone`, and the existing isolated execution path has no
authorized provider transport for this command. Both `bare` and `file` disclose
test bodies on a real scan; `file` also discloses implementation text. Do not
provide credentials to this fixture. The lockfile is not an image digest or
runtime attestation; production needs an independently verified, immutable Cell
image and a fixed approved recipe. No `npx` is needed at execution time.

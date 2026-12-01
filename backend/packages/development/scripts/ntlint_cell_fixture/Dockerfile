# Test fixture only. Build-time npm access; no install at runtime.
FROM node:24-bookworm-slim@sha256:f3690d9da7fcdea20facb2f14f08cbd0f6e442164d8b4bae44f11e850597b48f
WORKDIR /usr/local/lib/aiagent-ntlint
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund && rm -rf node_modules/.bin && npm cache clean --force
COPY scan-runner.mjs ./scan-runner.mjs
USER node
ENTRYPOINT ["/usr/local/bin/node", "/usr/local/lib/aiagent-ntlint/node_modules/noul-testlint/dist/main.mjs"]

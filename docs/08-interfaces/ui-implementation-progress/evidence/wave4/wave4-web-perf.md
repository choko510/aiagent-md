# Wave 4 React / Web UI Performance & Virtualization Evidence

- Generated UTC: `2026-12-07T03:56:18.092566Z`
- Raw JSON: [`bench_web_wave4.json`](./bench_web_wave4.json)
- Benchmark Script: [`ui-experiments/wave4-web-bench/bench_web_v8.py`](../../../../../ui-experiments/wave4-web-bench/bench_web_v8.py)
- Environment: `Windows-11-10.0.26320-SP0` (`AMD64`, `cpuCount=16`, Python `3.13.14`, headless Chromium via Playwright, `trials=5`, backend `FastAPI + InMemoryUiSpacesStore + InMemoryUiCustomizationStore`)

## 1. Implementation Summary (`VirtualizedMessageList` & `MessageFeed`)

- **Variable-height virtualization (`web/src/spaces-v8/VirtualizedMessageList.tsx`)**:
  - Activates automatically when `messages.length > 40` (`VIRTUALIZATION_THRESHOLD = 40`, `DEFAULT_OVERSCAN = 6`).
  - `FenwickOffsetTree` maintains variable slot heights in `Float64Array` with `O(log N)` updates, cumulative prefix sums, and binary-lifted offset lookup (`findIndexAtOffset`).
  - Single shared `ResizeObserver` caches real measured heights in `measuredMapRef` keyed by `(id, signature)` and preserves scroll anchor when prepending historical messages or when items above the viewport resize during smooth upward scrolling.
  - Preserves all `MessageFeed` `data-testid` attributes (`v8-feed`, `v8-messages`, `v8-msg-{id}`, `v8-msg-branch-thread-{id}`, `v8-msg-branch-channel-{id}`, `v8-msg-save-note-{id}`, `v8-msg-propose-space-{id}`, `v8-msg-surface-{id}`, `v8-proposals`, etc.) and near-bottom sticky auto-follow (`<= 64px` threshold).
- **Bounded coalescing streaming queue (`StreamCoalescingQueue` / `useStreamCoalescingQueue`)**:
  - Merges consecutive token/delta updates targeting the same message ID inside an animation-frame window (`minIntervalMs >= 16ms`) and bounds pending distinct slots to `MAX_COALESCED_PENDING = 32`.

## 2. Benchmark Summary (`P01`, `P02`, `P03`, `P09`, `P11`, `P12`)

### P01: Cold Launch & Paint (5 trials, Chromium `1440x900`)

| Metric | Median | Min | Max | Raw (5 trials) |
| --- | ---: | ---: | ---: | --- |
| `coldLaunchToAuthGateMs` | 571.889 ms | 512.149 ms | 600.427 ms | `[580.135, 600.427, 571.889, 560.9, 512.149]` |
| `authGateReadyMs` | 400.527 ms | 379.998 ms | 439.411 ms | `[439.411, 405.613, 400.527, 396.679, 379.998]` |
| `domContentLoadedMs` | 38.0 ms | 27.2 ms | 92.4 ms | `[92.4, 34.3, 38.0, 47.0, 27.2]` |
| `firstPaintMs` | 72.0 ms | 68.0 ms | 80.0 ms | `[80.0, 68.0, 72.0, 80.0, 68.0]` |
| `fcpMs` | 72.0 ms | 68.0 ms | 116.0 ms | `[116.0, 68.0, 72.0, 80.0, 68.0]` |

### P02 & P03: Memory & 3s Idle CPU (5 trials, `win32_psapi_private_usage_and_working_set`)

| Metric | Median | Min | Max | Raw (5 trials) |
| --- | ---: | ---: | ---: | --- |
| `cdpJsHeapUsedMib` | 4.901 MiB | 4.883 MiB | 4.925 MiB | `[4.883, 4.899, 4.901, 4.904, 4.925]` |
| `cdpJsHeapTotalMib` | 7.77 MiB | 7.52 MiB | 8.02 MiB | `[8.02, 7.52, 7.77, 8.02, 7.77]` |
| `cdpDomNodes` | 274.0 | 274.0 | 274.0 | `[274.0, 274.0, 274.0, 274.0, 274.0]` |
| `osPrivateMib` (4 Chromium procs) | 111.066 MiB | 110.547 MiB | 113.91 MiB | `[111.066, 110.945, 111.453, 113.91, 110.547]` |
| `osWorkingSetMib` (4 Chromium procs) | 277.84 MiB | 277.164 MiB | 280.0 MiB | `[277.164, 277.512, 277.84, 280.0, 278.18]` |
| `idleCpu1CorePct` (3s idle) | 0.0 % | 0.0 % | 0.0 % | `[0.0, 0.0, 0.0, 0.0, 0.0]` |
| `idleCpuSystemPct` (3s idle) | 0.0 % | 0.0 % | 0.0 % | `[0.0, 0.0, 0.0, 0.0, 0.0]` |

### P09: Vite Production Bundle & Gzip Breakdown (`assetCount = 24`)

- Total JS: `793486` bytes (`774.89` kB) raw / `242330` bytes (`236.65` kB) gzip
- Total CSS: `85652` bytes (`83.64` kB) raw / `15907` bytes (`15.53` kB) gzip
- Total Dist Assets (`index.html` + 23 asset chunks): `879599` bytes (`858.98` kB) raw / `258536` bytes (`252.48` kB) gzip

| Key Chunk | Path | Raw Bytes (kB) | Gzip Bytes (kB) |
| --- | --- | ---: | ---: |
| `index.js` | `assets/index-DVugaTCe.js` | `288278` (281.52 kB) | `89347` (87.25 kB) |
| `SpacesV8App.js` | `assets/SpacesV8App-2abJTeu1.js` | `183594` (179.29 kB) | `51932` (50.71 kB) |
| `v8.js` | `assets/v8-BdNgHJbc.js` | `73205` (71.49 kB) | `20101` (19.63 kB) |
| `V8ShellScaffold.js` | `assets/V8ShellScaffold-12j33x_Y.js` | `52221` (51.0 kB) | `15329` (14.97 kB) |
| `SpacesV8App.css` | `assets/SpacesV8App-6s3al93M.css` | `43130` (42.12 kB) | `6816` (6.66 kB) |
| `v8.css` | `assets/v8-WWKXNEeK.css` | `21479` (20.98 kB) | `4036` (3.94 kB) |
| `index.css` | `assets/index-CArNajke.css` | `21043` (20.55 kB) | `5055` (4.94 kB) |

### P11: 10,000 Variable-Height Virtualized Scroll & Anchor Preservation (5 trials, 150 frames)

| Metric | Median | Min | Max | Raw (5 trials) |
| --- | ---: | ---: | ---: | --- |
| `frameP95Ms` | 16.7 ms | 16.7 ms | 16.8 ms | `[16.8, 16.8, 16.7, 16.7, 16.7]` |
| `frameP50Ms` | 16.7 ms | 16.7 ms | 16.7 ms | `[16.7, 16.7, 16.7, 16.7, 16.7]` |
| `frameMaxMs` | 16.8 ms | 16.8 ms | 16.8 ms | `[16.8, 16.8, 16.8, 16.8, 16.8]` |
| `maxRenderedDomNodes` (`.v8-msg`) | 18.0 | 18.0 | 18.0 | `[18.0, 18.0, 18.0, 18.0, 18.0]` |

- **Historical Prepend Scroll-Anchor Check** (`prependSyntheticMessages(25)` from `10000` -> `10025` messages at 45% scroll depth):
  - `targetTestId`: `v8-msg-synth-4502`
  - `topBefore`: `191.8125` px, `topAfter`: `192.09375` px
  - `anchorDriftPx`: **`0.28125` px** across all 5 trials.

### P12: High-Frequency Streaming Coalescing Queue (`55 Hz` / >50 updates/s for 2000ms, 5 trials)

| Metric | Median | Min | Max | Raw (5 trials) |
| --- | ---: | ---: | ---: | --- |
| `frameP95Ms` | 16.8 ms | 16.7 ms | 16.8 ms | `[16.8, 16.7, 16.7, 16.8, 16.8]` |
| `frameP50Ms` | 16.7 ms | 16.7 ms | 16.7 ms | `[16.7, 16.7, 16.7, 16.7, 16.7]` |
| `droppedFramesOver33Ms` | 0.0 | 0.0 | 0.0 | `[0.0, 0.0, 0.0, 0.0, 0.0]` |
| `commitsPerSec` | 39.17 | 37.2 | 41.65 | `[39.17, 41.65, 37.67, 39.18, 37.2]` |
| `totalPushed` | 112.0 | 111.0 | 112.0 | `[112.0, 112.0, 111.0, 112.0, 112.0]` |
| `totalCoalesced` | 33.0 | 28.0 | 37.0 | `[33.0, 28.0, 35.0, 33.0, 37.0]` |
| `maxObservedLen` (cap `32`) | 1.0 | 1.0 | 1.0 | `[1.0, 1.0, 1.0, 1.0, 1.0]` |

## 3. Comparison Screenshots

- Desktop Home & Pinned Flyout (`1440x900`, `72671` bytes): [`v8_desktop_home.png`](./screenshots/v8_desktop_home.png)
- Desktop Space, IR Surface & Right Panel (`1440x900`, `97482` bytes): [`v8_desktop_space_panel.png`](./screenshots/v8_desktop_space_panel.png)
- Desktop Customization Studio & PreviewSandbox (`1440x900`, `166753` bytes): [`v8_desktop_studio_preview.png`](./screenshots/v8_desktop_studio_preview.png)
- Mobile Space View (`390x844`, `38242` bytes, `noHorizontalOverflow: true`): [`v8_mobile_390x844.png`](./screenshots/v8_mobile_390x844.png)

## 4. Additive CI Workflow

- Added [`.github/workflows/ui-spaces-v8.yml`](../../../../../.github/workflows/ui-spaces-v8.yml) (path-filtered to `web/**`, `client-ui-rs/**`, `contracts/ui/**`, `ui-shared/**`, and itself) covering Web UI check/build, Canonical UI IR validator parity (`validator.parity.mjs`), and desktop client workspace test/clippy/release smoke gates.

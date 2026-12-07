# Wave 4 React / Web UI Performance & Virtualization Evidence

- Generated UTC: `2026-12-07T04:03:25.191727Z`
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
| `coldLaunchToAuthGateMs` | 524.118 ms | 521.791 ms | 640.565 ms | `[640.565, 524.118, 522.787, 525.399, 521.791]` |
| `authGateReadyMs` | 376.283 ms | 373.344 ms | 474.654 ms | `[474.654, 375.26, 376.283, 373.344, 377.226]` |
| `domContentLoadedMs` | 30.4 ms | 29.5 ms | 118.2 ms | `[118.2, 30.2, 29.5, 31.3, 30.4]` |
| `firstPaintMs` | 64.0 ms | 60.0 ms | 108.0 ms | `[108.0, 60.0, 64.0, 64.0, 60.0]` |
| `fcpMs` | 64.0 ms | 60.0 ms | 144.0 ms | `[144.0, 60.0, 64.0, 64.0, 60.0]` |

### P02 & P03: Memory & 3s Idle CPU (5 trials, `win32_psapi_private_usage_and_working_set`)

| Metric | Median | Min | Max | Raw (5 trials) |
| --- | ---: | ---: | ---: | --- |
| `cdpJsHeapUsedMib` | 4.918 MiB | 4.916 MiB | 4.972 MiB | `[4.916, 4.918, 4.941, 4.917, 4.972]` |
| `cdpJsHeapTotalMib` | 7.77 MiB | 7.77 MiB | 7.77 MiB | `[7.77, 7.77, 7.77, 7.77, 7.77]` |
| `cdpDomNodes` | 274.0 | 274.0 | 274.0 | `[274.0, 274.0, 274.0, 274.0, 274.0]` |
| `osPrivateMib` (4 Chromium procs) | 110.719 MiB | 109.73 MiB | 112.57 MiB | `[112.57, 109.73, 110.809, 110.719, 109.996]` |
| `osWorkingSetMib` (4 Chromium procs) | 277.355 MiB | 276.754 MiB | 280.344 MiB | `[280.344, 277.363, 277.355, 277.301, 276.754]` |
| `idleCpu1CorePct` (3s idle) | 0.0 % | 0.0 % | 0.518 % | `[0.518, 0.0, 0.0, 0.518, 0.0]` |
| `idleCpuSystemPct` (3s idle) | 0.0 % | 0.0 % | 0.032 % | `[0.032, 0.0, 0.0, 0.032, 0.0]` |

### P09: Vite Production Bundle & Gzip Breakdown (`assetCount = 24`)

- Total JS: `793731` bytes (`775.13` kB) raw / `242440` bytes (`236.76` kB) gzip
- Total CSS: `94651` bytes (`92.43` kB) raw / `16967` bytes (`16.57` kB) gzip
- Total Dist Assets (`index.html` + 23 asset chunks): `888843` bytes (`868.01` kB) raw / `259707` bytes (`253.62` kB) gzip

| Key Chunk | Path | Raw Bytes (kB) | Gzip Bytes (kB) |
| --- | --- | ---: | ---: |
| `index.js` | `assets/index-c5oxHl2c.js` | `288278` (281.52 kB) | `89350` (87.26 kB) |
| `SpacesV8App.js` | `assets/SpacesV8App-CfmQPKjd.js` | `183839` (179.53 kB) | `52018` (50.8 kB) |
| `v8.js` | `assets/v8-DbYwgM5t.js` | `73205` (71.49 kB) | `20100` (19.63 kB) |
| `V8ShellScaffold.js` | `assets/V8ShellScaffold-Hv9JggGZ.js` | `52221` (51.0 kB) | `15330` (14.97 kB) |
| `SpacesV8App.css` | `assets/SpacesV8App-DYqbq7Ad.css` | `52129` (50.91 kB) | `7876` (7.69 kB) |
| `v8.css` | `assets/v8-WWKXNEeK.css` | `21479` (20.98 kB) | `4036` (3.94 kB) |
| `index.css` | `assets/index-CArNajke.css` | `21043` (20.55 kB) | `5055` (4.94 kB) |

### P11: 10,000 Variable-Height Virtualized Scroll & Anchor Preservation (5 trials, 150 frames)

| Metric | Median | Min | Max | Raw (5 trials) |
| --- | ---: | ---: | ---: | --- |
| `frameP95Ms` | 16.7 ms | 16.7 ms | 16.8 ms | `[16.7, 16.8, 16.7, 16.8, 16.7]` |
| `frameP50Ms` | 16.7 ms | 16.7 ms | 16.7 ms | `[16.7, 16.7, 16.7, 16.7, 16.7]` |
| `frameMaxMs` | 16.8 ms | 16.8 ms | 16.8 ms | `[16.8, 16.8, 16.8, 16.8, 16.8]` |
| `maxRenderedDomNodes` (`.v8-msg`) | 18.0 | 18.0 | 18.0 | `[18.0, 18.0, 18.0, 18.0, 18.0]` |

- **Historical Prepend Scroll-Anchor Check** (`prependSyntheticMessages(25)` from `10000` -> `10025` messages at 45% scroll depth):
  - `targetTestId`: `v8-msg-synth-4502`
  - `topBefore`: `177.3125` px, `topAfter`: `177.59375` px
  - `anchorDriftPx`: **`0.28125` px** across all 5 trials.

### P12: High-Frequency Streaming Coalescing Queue (`55 Hz` / >50 updates/s for 2000ms, 5 trials)

| Metric | Median | Min | Max | Raw (5 trials) |
| --- | ---: | ---: | ---: | --- |
| `frameP95Ms` | 16.7 ms | 16.7 ms | 16.7 ms | `[16.7, 16.7, 16.7, 16.7, 16.7]` |
| `frameP50Ms` | 16.7 ms | 16.7 ms | 16.7 ms | `[16.7, 16.7, 16.7, 16.7, 16.7]` |
| `droppedFramesOver33Ms` | 0.0 | 0.0 | 0.0 | `[0.0, 0.0, 0.0, 0.0, 0.0]` |
| `commitsPerSec` | 41.63 | 38.66 | 44.61 | `[38.66, 40.16, 44.61, 41.63, 43.13]` |
| `totalPushed` | 112.0 | 112.0 | 112.0 | `[112.0, 112.0, 112.0, 112.0, 112.0]` |
| `totalCoalesced` | 28.0 | 22.0 | 34.0 | `[34.0, 31.0, 22.0, 28.0, 25.0]` |
| `maxObservedLen` (cap `32`) | 1.0 | 1.0 | 1.0 | `[1.0, 1.0, 1.0, 1.0, 1.0]` |

## 3. Comparison Screenshots

- Desktop Home & Pinned Flyout (`1440x900`, `56548` bytes): [`v8_desktop_home.png`](./screenshots/v8_desktop_home.png)
- Desktop Space, IR Surface & Right Panel (`1440x900`, `97482` bytes): [`v8_desktop_space_panel.png`](./screenshots/v8_desktop_space_panel.png)
- Desktop Customization Studio & PreviewSandbox (`1440x900`, `166637` bytes): [`v8_desktop_studio_preview.png`](./screenshots/v8_desktop_studio_preview.png)
- Mobile Space View (`390x844`, `36597` bytes, `noHorizontalOverflow: true`): [`v8_mobile_390x844.png`](./screenshots/v8_mobile_390x844.png)

## 4. Additive CI Workflow

- Added [`.github/workflows/ui-spaces-v8.yml`](../../../../../.github/workflows/ui-spaces-v8.yml) (path-filtered to `web/**`, `client-ui-rs/**`, `contracts/ui/**`, `ui-shared/**`, and itself) covering Web UI check/build, Canonical UI IR validator parity (`validator.parity.mjs`), and desktop client workspace test/clippy/release smoke gates.

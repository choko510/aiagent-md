# V8 Reference Probe (`spaces-v8.html`)

Reproducible headless Chromium Playwright verification harness for the pinned Spaces V8 UX reference (`spaces-v8.html`, `75,146` bytes, SHA-256 `5e90de33d7da4030f54fbedd08e4f3e0589060ecf12b2d9651707adc9fd4e5b1`).

## Run

```powershell
python ui-experiments/v8-reference-probe/probe_v8_reference.py
```

Optional flags:
- `--html-path <path>`: Override reference HTML path (SHA-256 and size are still strictly verified).
- `--out-dir <path>`: Override output directory for screenshots and `v8_reference_trace.json`.

## What It Verifies

1. **PC `1440x900`**:
   - Home empty state (`v8_ref_pc_home_empty.png`)
   - First send creates an independent personal chat and moves composer to bottom (`v8_ref_pc_chat.png`)
   - Home rail hover (>200ms) opens overlay flyout without altering main chat width, search filters items, `Escape` closes and restores focus
   - Space selection switches immediately to `main` channel with Discord-style channel list (`v8_ref_pc_space.png`)
   - Right workspace panel opens with 4 tabs (`スレッド` / `メモ` / `成果物` / `実行`) (`v8_ref_pc_panel.png`)
   - Activity view, filter, mock Approval dialog (`v8_ref_pc_activity.png`), and Light/Dark theme toggle (`v8_ref_pc_light.png`)
   - Chromium AXTree / ARIA snapshot, button accessible names, Tab focus order, and `Escape` dialog dismissal
2. **Japanese IME & Input (`1440x900`)**:
   - CDP `Input.imeSetComposition` (`にほんご`) -> `Enter` with `isComposing=true` does NOT send -> `Input.insertText` (`日本語` / `compositionend`) -> `Enter` with `isComposing=false` sends
   - Multi-line `Shift+Enter` without premature send
   - Copy/Paste (`Control+A` / `Control+C` / `Control+V`)
3. **Mobile `390x844` and `360x800`**:
   - No top horizontal server bar
   - Left navigation drawer open/close, back button (`#closeNav`), `Escape` close (`v8_ref_mobile_390_drawer.png`)
   - Space/channel views with zero horizontal overflow (`scrollWidth <= innerWidth`) (`v8_ref_mobile_390.png`, `v8_ref_mobile_360.png`)
   - Full-width right panel slide-over with zero horizontal overflow

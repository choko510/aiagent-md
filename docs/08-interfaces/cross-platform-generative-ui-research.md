# Cross-platform client, declarative UI and AI customization — research & implementation roadmap

> Status: **Draft / research companion / NOT LOCKED / NOT RUN**. 2026-12-03 (R1 review incorporated).
> Baseline: main at [b95297613f5d8c107af6285863bcea1ae99b50b1](https://github.com/choko510/aiagent-md/commit/b95297613f5d8c107af6285863bcea1ae99b50b1), Wave 3 merge #147. Wave 4 [#148](https://github.com/choko510/aiagent-md/pull/148) is WIP; [#112](https://github.com/choko510/aiagent-md/pull/112) is independent. Neither is modified or a prerequisite for this document's merge.
> This is a non-normative companion, outside the original 88 canonical modules. No production code, dependencies, schema migrations, policy, locked contracts or active implementation PRs change. The spec-index link is discoverability only; it does not register a canonical/audited companion ID. Owner approval and a subsequent ADR are required before replacing React/Tauri or making Rust mandatory.

## 0. Product intent and decisions under consideration

ユーザーの目標は、Windows・iPhone・Android・Webで同じ操作感・外観・拡張を可能にし、軽量なクライアントを構築することである。AI自身がテーマ、ウィジェット、画面、ワークフロー、プラグインを生成・修正できるようにする。ただしAIが誤った生成物を出しても、通常の会話・承認・停止・履歴閲覧・復旧を失わないことを優先する。

- D1: egui/eframeをネイティブ共通UIの第一PoC候補とする。採用確定ではない。
- D2: JSONデザイントークン＋有限の宣言型UI IR（中間表現）＋型付きAction Intentを設計する。既存Reactにも同じIRのアダプターを用意できる。UI共通化をレンダラーの共通化だけに依存させない。
- D3: AIが作成したテーマ・UIはデータであり、実行可能コードではない。機能を表現できないときはカタログ拡張提案または既存Skill/MCPへ委譲。任意JS/Rust/HTML/CSS、動的コンポーネントimport、任意シェーダーを初期IRに入れない。
- D4: 高度なWASM拡張は別フェーズ。Windowsで隔離Workerを検証し、モバイルとWebでは当初無効。必要な計算は既存Runtime Cellへ委譲。WASMは安全性やストア審査を自動保証しない。
- D5: Python-first・DB/Task/Run/Event/Approval/Sentinelの正本、Device Agentの独立権限を維持する。React/Tauriは比較対象・フォールバックとして残し、PoC失敗でも現行製品は動く。
- D6: AI Customization Studioは既存のExtension Marketplaceに種類を追加する方向を検討し、別の権限・承認・実行基盤は作らない。生成物を自動有効化しない。

## 1. 現行リポジトリとの整合

基準SHAでAGENTS.md、README、Web UI仕様、Device Client仕様、Marketplace仕様、Sentinel仕様、spec-index、web/package.json、device-client/READMEを読んだ。READMEの古い状態説明だけを現状の実装証拠にはしない。Wave 4の全差分および全コード監査は未実施で、実装直前に再照合する。

| 現行の所有者・参照 | 確認した事実 | 本提案との関係 |
|---|---|---|
| [AGENTS](../../AGENTS.md) / [Architecture Decisions](../00-foundation/architecture-decisions.md) | ADR-036〜040 Python-first、React/TS、Rustは任意。canonical JSON Schema→Pydantic/生成TS型 | Rustクライアント採用には新ADRが必要。BackendをRustへ移さない |
| [web-chat-interface](web-chat-interface.md) / [web/package.json](../../web/package.json) | React 19.2、Vite、Task GET+redacted SSE、明示承認、再接続 | UIは同じ状態投影の消費者。新しいRunや承認正本を作らない |
| [realtime-events](realtime-events.md) / [rest-api](rest-api.md) | 既存API・eventの所有者 | UIストリームは補助viewとして協議、独自のTask状態を生まない |
| [local-device-rust-client](../16-app-development/local-device-rust-client.md) / [device-client README](../../device-client/README.md) | ADR-041、Rust Agent＋Tauri 2 UI。READMEはmock sliceを説明、レビューには未完の実機/認可項目 | デバイス制御と一般チャットGUIを分離。UI置換でPair/Stop/IPC/署名の防御を失わない。現時点の全実装状態は断定しない |
| [Marketplace](extension-marketplace.md) / [MarketplacePanel](../../web/src/components/MarketplacePanel.tsx) | 既存Skill/MCPの検索、インストール設計、検疫、digest、CAS、再承認 | client-theme/client-ui/client-wasm種類を所有者と協議。既存extension IDやSDKと衝突させない |
| [Skill lifecycle](../06-memory-skills/skill-lifecycle-implementation.md) / [plugins](../06-memory-skills/plugins-recipes-and-hooks.md) | 既存Skill/Plugin契約の参照先 | client extensionとAgent Skillを別能力にし、依存・revocationは正本経由 |
| [Tool Gateway](../03-tools/tool-execution-gateway.md) / [Approval](../03-tools/tool-approval-and-policy.md) / [Sentinel](../09-security/sentinel-authority.md) | typed intent、policy、budget、approval、ledger、実送信認可 | 表示と権限を分離。すべての外部作用を既存経路へ。ローカル操作はDevice Gateway/Local Policy |
| [Runtime Cell](../09-security/runtime-cell-isolation.md) | Trusted/Untrusted VM境界 | AI生成コードのbuild/testは既存の隔離実行。クライアントのWorkerは本番VM境界の代替ではない |
| [spec-index](../00-foundation/spec-index.md) | 88原本の証跡とcompanion仕様 | この文書は追加参考資料のみ。将来index/ADR/契約更新はowner承認後 |

既存のWeb・Device・Marketplace・Skill・MCPの実装が今後変わっても、権限がUI表示と同義にならない原則を維持する。UIのプレビューは本番ツールや実デバイスを操作しない。

## 2. OSS調査・採用と非採用

### 2.1 Chromaforge: ネイティブとブラウザーで共通のegui

参照時のmain HEAD: [60f0aceda684f23e4ba2c24bd92f0161a875b4a3](https://github.com/emmertex/chromaforge/commit/60f0aceda684f23e4ba2c24bd92f0161a875b4a3)。mainの次のファイルを取得した（blob SHA併記。実行・ビルドはしていない）。

- [apps/web/Cargo.toml](https://github.com/emmertex/chromaforge/blob/main/apps/web/Cargo.toml) blob 8d94d1ce45396b3a149540a6315a6115a54f279c: lcc-engine / lcc-ui-eguiを共有。wasm32でeframeのglow、wasm-bindgen、web-sys、js-sys。Web固有のAPIをtarget別依存に閉じ込めている。
- [docs/web.md](https://github.com/emmertex/chromaforge/blob/main/docs/web.md) blob b7cd0bc125affde6db66750097722f5ddaa7f45d: 共通eguiをWASMへ、WebGL2描画、cargo xtask web、OPFS/Worker。デスクトップのGUIをHTMLへ書き直さない。Web Workerに重い画像処理を移す。
- [README](https://github.com/emmertex/chromaforge/blob/main/README.md) / [Releases](https://github.com/emmertex/chromaforge/releases): desktop/Android/Web配布の根拠。iOSの製品実証とは見なさない。

採用候補: app shell / shared UI / core / platform adapterの分割、target別Cargo features、静的Web配布、Worker、WebGL2 fallback、ブラウザー保存の抽象化、touch向けレスポンシブ。画像処理エンジンやLightroom向けモデルは不要。WASM容量やRAMを他製品の測定結果から推定しない。コード移植前にLICENSE、個別依存・フォント・素材、上流コミット、NOTICEを確認する。Chromaforgeのコード再配布権は今回確定していないため、そのままコピーしない。

### 2.2 Serein: デザインシステム・テーマ・WASM

参照時のmain HEAD: [59925a0fcd5b0ceeecd96e8e7e86fe4c8b860590](https://github.com/ViceVerse-cz/Serein/commit/59925a0fcd5b0ceeecd96e8e7e86fe4c8b860590)。

| ソース | 観察 | aiagent-mdへの適用 |
|---|---|---|
| [design.rs](https://github.com/ViceVerse-cz/Serein/blob/main/crates/ui/src/design.rs) blob 92420f597856aee6735b9a4132f7b2b5da9246ba | Palette、ExtensionPalette、背景TextureHandle、glass_frame、Painter/Mesh | 意味ベースの色、共通部品、GPU資源寿命。グローバル状態をそのまま移植せずwindow/user単位のimmutable theme snapshot |
| [theme-api.md](https://github.com/ViceVerse-cz/Serein/blob/main/docs/theme-api.md) | 色と制限された数値、バージョン付きmanifest、WASM不要、範囲外/未知field拒否、reset shortcut、プレビュー取消 | 宣言型テーマ、既定値補完、アクセシビリティ保護、プレビューの独立性、緊急復帰 |
| [extensions.md](https://github.com/ViceVerse-cz/Serein/blob/main/docs/extensions.md) | versioned capability/action/invocation/result、digestと長さを固定したcatalog、同意、snapshot投影、preview imageの制限 | client UI SDKに内部eguiオブジェクトを渡さず、許可済みread projectionとaction intentのみ |
| [extensions/Cargo.toml](https://github.com/ViceVerse-cz/Serein/blob/main/crates/extensions/Cargo.toml) blob 0c6122e65a0837759bbda700095070f0160221cf | wasmi =2.0.4、portable-dispatch/validate | interpreter候補、version/advisoryは導入時再検証 |
| [runtime.rs](https://github.com/ViceVerse-cz/Serein/blob/59925a0fcd5b0ceeecd96e8e7e86fe4c8b860590/crates/extensions/src/runtime.rs) | code searchでfuel有効、start禁止、recursion cap設定を確認 | guestとhostの両予算。runtime全体の監査は別途必要 |
| [Cargo.toml](https://github.com/ViceVerse-cz/Serein/blob/main/Cargo.toml) blob 74ed725271becca9a8b4a1b0f806c0dc1d4497ba | MIT OR Apache-2.0、egui revision pin、vendor/eguiへのpatch、wgpu/accesskit | Sereinは純粋なupstream eguiだけではない。fork依存・patch debtを評価し、上流版を優先 |

非採用: Discord固有API、認証・fingerprinting・音声基盤、全拡張権限のコピー、vendor fork丸ごと移植。テーマによる自由なCSSやパネル再配置はSereinの標準テーマ機能ではない。aiagent-mdの宣言型画面編集は追加設計。Sereinの許可範囲をaiagent-mdの安全証明とみなさない。

### 2.3 Agent UI標準

| 候補と一次資料 | 特徴 | 採用判断 |
|---|---|---|
| [Google A2UI](https://a2ui.org/concepts/components/) / [v1.0 schemas](https://a2ui.org/specification/v1.0/schemas/) / [Google blog](https://developers.googleblog.com/en/introducing-a2ui-an-open-project-for-agent-driven-interfaces/) | catalog、flat component IDs、surface、data binding、actions。描画はhost | 最優先で互換profileを検討。無制限function/catalogやremote schema取得を禁止し、canonical IRへ正規化 |
| [AG-UI state](https://github.com/ag-ui-protocol/ag-ui/blob/main/docs/concepts/state.mdx) / [events](https://github.com/ag-ui-protocol/ag-ui/blob/main/docs/concepts/events.mdx) | snapshot/deltaとagent-client stream | transport adapter候補。既存SSEや永続Task/Runを置き換えない。reasoning/private metadataを無条件表示しない |
| [MCP Apps](https://github.com/modelcontextprotocol/ext-apps/blob/main/specification/2026-01-26/apps.mdx) / [overview](https://apps.extensions.modelcontextprotocol.io/api/documents/overview.html) | ui:// resource、sandboxed iframe、host bridge、HTML profile | raw HTMLをnative IRに変換したと偽らない。初版はtext/structured data。将来Web専用隔離viewerは別ADR、CSP/opaque origin/egress/bridgeを検証 |
| [A2UI + MCP Apps](https://developers.googleblog.com/a2ui-and-mcp-apps/) | application/a2ui+jsonの連携例 | MIMEを信用せずMCP adapterのresultを再検証 |

A2UIはUI構造、AG-UIはagent接続、MCP Appsはtool UI配布の別軸。どれも既存の認証、承認、ledgerの置換ではない。version negotiationと固定schema digestを実装前に決める。外部プロトコルの完全互換は未確認。

### 2.4 GUIフレームワーク選定

| 方式 | 4環境 / Web | 長所 | 最大の懸念 |
|---|---|---|---|
| egui/eframe/wgpu + glow | Windows/Android/Web実例、iOS要PoC | WebViewなし、Rust、Painter、共通UI | CanvasのIME/選択/読み上げ、可変高さリスト、mobile実装負担 |
| 既存React + Tauri 2 | React Web＋Tauri native | 移行小、DOM/IME/アクセシビリティ、既存資産 | WebViewプロセスとメモリ、プラットフォーム差 |
| Flutter | 4対象を候補とする | 独自描画、成熟したmobile UI | Dart再実装、WASM/Webサイズ、Rust FFI境界 |
| Dioxus desktop/mobile/web | WebView版とnative rendererは別 | Rust RSX/DOMに近いUI | native/Blitzの機能・成熟度、WebView版では軽量効果が未保証 |
| Slint | 4対象の成熟度を個別検証 | 小規模GUI・CPU描画 | Web/IME/複雑なチャット/ライセンス選択 |
| React DOM + egui native | 共通IR/デザイン契約、描画実装は2系統 | WebのIME/a11yを維持、移行容易 | renderer間の差分テスト、UIコード完全共通ではない |

参照: [eframe README](https://github.com/emilk/egui/blob/main/crates/eframe/README.md)、[eframe changelog](https://github.com/emilk/egui/blob/main/crates/eframe/CHANGELOG.md)、[Tauri architecture](https://v2.tauri.app/concept/architecture/)、[Tauri frontend](https://v2.tauri.app/start/frontend/)。eframe READMEの主要対象にiOSは列挙されない一方changelogにiOS修正履歴がある。正式サポート・実機品質は未確認。Flutter/Dioxus/Slintは比較候補で今回は各最新SDKの全監査はしていない。

結論: eguiをPoCの第一候補とし、React fallbackを必須とする。既存Tauriを直ちに撤去しない。軽量性は同じ機能・同じデータ・releaseビルドで計測する。過去の小規模GUI RAM測定を本製品の実測と記載しない。

## 3. 提案アーキテクチャ

```text
Python backend (authoritative Task/Run/Approval/Evidence/Skill/MCP)
     | existing authenticated REST + redacted SSE / resume
     v
Client API / projection / local presentation state (no authority)
     |                           independent Rust Device Agent
     |                           owner-bound IPC, trusted Stop
     v
Trusted shell: chat text, composer, auth, approval, Stop, settings, recovery
     |                       ^
     | mounts bounded view   | typed intent / user gesture
     v                       |
Validator -> immutable ValidatedSurface -> component catalog -> renderer
  ^             ^                                    |
  |             |                           egui native/wasm OR React DOM
  |         Theme snapshot
  |
Ephemeral reply UI / tool structured result -> validate -> mount (no install)
Persistent theme/widget -> quarantine -> preview -> user save/enable -> activation CAS
Executable extension -> quarantine -> isolated build/preview -> approval -> activation CAS
Sanitized WASM result -> validate -> mount (no authority)
  (optional code build: existing Untrusted Execution VM, not host shell)
```

候補crate（命名未確定）: client-contracts（canonical schema生成）、client-ui-model（typed IR/validation）、client-theme、client-render-egui、client-transport、client-platform、client-shell、client-extension-host（optional）、client-app-desktop/mobile/web。既存webにReact renderer adapterを追加。依存はmodel→rendererの逆方向に流さず、UIからBackend内部DBやDevice鍵を触らない。OS固有crateはcfg/featureで分離し、Web buildにwasmi/WASI/IPC/desktop driverを無条件リンクしない。

共有: component catalog、interaction semantics、design tokens、view-state、API contract、fixture corpus。OS固有: input/IME、clipboard、file picker、secure credentials、notification、storage、GPU surface、accessibility。一般クライアントはローカルDevice Agentなしでも使える。Webは同一originでCSP、cookie/CSRF、CORS、SSEの契約を維持。モバイル認証は現行ownerと協議し、プラグインにtokenを渡さない。

## 4. 宣言型UI IR v0（設計例、正式schemaではない）

データのみ。flat node graph＋stable ID、root、catalog version、revision、fallback text。データbindingとactionは別typed registryで解決する。AIから来たtenant/owner/run/action approvalなどは権限の根拠にしない。真正なcontextは認証済みhostが付与する。以下のJSONはmock projectionを使用する説明用fixture。

```json
{
  "schemaVersion": 1,
  "catalog": "aiagent.basic.v1",
  "surfaceId": "usage-demo",
  "revision": 1,
  "root": "root",
  "fallbackText": "モデル別の使用量は使用状況画面で確認できます。",
  "nodes": [
    {"id": "root", "kind": "Column", "children": ["title", "cost", "refresh"]},
    {"id": "title", "kind": "Text", "props": {"text": "API使用量"}},
    {"id": "cost", "kind": "Text", "props": {"binding": "usage.monthlyLabel"}},
    {"id": "refresh", "kind": "Button", "props": {"label": "更新", "actionId": "refresh-usage"}}
  ],
  "actions": [{"id": "refresh-usage", "kind": "ReadProjection", "projection": "usage.summary"}]
}
```

初期Catalog: Text/RichText（安全Markdown）、Column/Row/Grid、Divider/Card、Image(opaque artifact ID)、Badge、Progress、Table（paged）、Chart(line/bar)、Button、Toggle、Select、TextInput（非秘密）、Form、Tabs、Error/Fallback。二段階: layout/data validation→render. Node typesはallowlist、unknown version/componentはfallback。ID長・charset・一意性・root存在・参照先・閉路・最大深さ・orphan/shared-referenceによる描画増幅を検証。初期はtree制約で1 parent。Schemaだけでgraphやcapabilityは証明できないためsemantic validator必須。重複JSON key、NaN/Inf、overflow、未知field、超過byte/UTF-8、悪意あるcontrol/bidiを扱う。ユーザーの正常な日本語やRTL自体は拒否しない。

Bindingは事前登録projectionのfield IDまたは限定path。任意式、eval、template code、regex、再帰、外部ref、secret field、prototype traversalは禁止。条件/繰返しを追加する際は型付きpure operator・有限配列・展開後上限。AI提供のrole/priorityを信頼しない。URLは単なる文字列ではなく安全なopaque resource参照。自動fetch/hover prefetch禁止。表示可能な外部リンクもhostで分類しユーザー操作を要求する。

ActionはUI→hostが検証したintent→既存API。ローカル選択、表示切替、read projection、既存フォームsubmit、Tool Intent提案等を区別。button clickは任意Toolの承認ではない。run/owner/tenant/resource/revision/policy epoch/expiry、idempotencyをhostが束縛し、既存の認可・副作用ledgerを通す。クリック後の権限失効・二重クリック・UNKNOWN effectを扱う。拡張UIから実承認画面を模倣・上書きさせない。trusted shellが常に発行主体、権限、対象、金額等を表示する。

### 4.0 Surface lifecycle and capability boundary (R1)

| Class | Lifetime / consent | Authority |
|---|---|---|
| Ephemeral reply UI | message/surface revision; validated on receipt; display needs no installation or approval; expires with view/session, history may retain only authorized presentation data | read only the message's allowed projection by default; local interactions only; other intents require normal host/API authorization |
| Persistent theme/widget | explicit save and enable of exact candidate digest; draft/preview is inert; disable/remove/update independently | theme has zero data/action capability; widget receives explicit scoped grants |
| Executable extension | quarantine, isolated build/preview, explicit install and capability grant, then enable; no implicit escalation from ephemeral/persistent UI | approved host imports only; independent execution authorization and revocation |

A reply can propose saving a widget but cannot promote itself; saving/enable consent never approves an external effect. The trusted shell owns input/approval/Stop and the normal Task/Run view, not a generated surface.

Per-extension/surface capability contract (proposal): host-issued identity, tenant/user/workspace, installation/release digest or message/surface identity, explicit projection + field + resource-scope allowlist, action kind + target scope, expiry, policy/revocation epoch. Default deny; theme has none. Effective scope = declared requirements ∩ explicit grants ∩ current user/tenant policy ∩ current context. Resolve data in a broker, return only minimized authorized fields; do not pass the full user projection or arbitrary resource identifiers to the renderer/guest. A pricing widget cannot read chat history merely because its owner can. Resolve dynamic bindings and resource fetches under the same scope, including subscriptions/cached responses; scope or account changes invalidate caches, queued events and in-flight results. Enforce at server/Gateway or Device IPC for authoritative operations, not just in client visibility checks. Re-check on dispatch and result commit; stale or forged identity/release/epoch is rejected. No action or read grant inferred from generated content.

### 4.1 Streamingと復旧

AIのpartial JSONを直接描画しない。完全なbounded record→parse→schema→semantic→authorization→offscreen/staged state→commit。初版はsnapshot優先。後にpatchを採用するならbaseRevision/nextRevision/digest、sequence、duplicate handling、CAS、全体再検証、schema pin。破損/欠落/順序逆転/未知versionはsnapshot再取得。生成の途中で一部ノードが失敗しても前回確定surfaceを残す。Task SSE cursorとUI revisionは別であり、UI破棄でRun取消はしない。認証切替・revocation時はstale view/queue/actionを破棄。古いLKGが他アカウントのデータを表示しないようowner/tenantを束縛する。

### 4.2 Resource budgets（PoC初期値、実測後に調整）

| 項目 | 初期提案 | 超過時 |
|---|---:|---|
| 入力1 snapshot | 256 KiB UTF-8 | parse前拒否 |
| nodes / tree depth / children per node | 256 / 16 / 64 | reject surface |
| 一文字列 / data model | 8 KiB / 256 KiB | fallback/truncate with notice |
| expanded rows / series points | 500 / 1,000 | pagination/downsample |
| active dynamic surfaces | 16 | defer / bounded LRU |
| 更新頻度 / queue | 10 Hz per surface / 32 global queued presentation records | coalesce/drop non-authoritative presentation only |
| aggregate dynamic update budget | 30 accepted presentation updates/sec across all surfaces (provisional) | fair coalescing, defer offscreen; independent trusted input/Stop path |
| dynamic UI work | p95 4 ms/frame target | skip/defer; never block trusted controls |
| texture cache | 32 MiB mobile / 64 MiB desktop | evict with accounting |
| theme image | 4 MiB compressed / 4 MP decoded | reject before allocation; actual decoder cap |
| plugin package / wasm / guest linear memory | 16 / 4 / 16 MiB | quarantine/trap |
| plugin total worker memory | 64 MiB starting target | process cap/kill when supported |
| guest fuel / output / invocation concurrency | 1e7 / 256 KiB / 1 per plugin, 2 global | trap/queue cap |
| guest deadline / host API deadline | 250 ms / explicit bounded async | cancel/kill; no unsafe in-process thread termination |
| private plugin storage | 1 MiB, per tenant+owner+plugin | quota error, no arbitrary FS |

全体予算（active surface、font、texture、decoded bytes、GPU buffer、in-flight work、model tokens、host allocations、cache、disk）を別計上し、個別上限を大量surfaceで回避させない。検証CPU・GC・allocator・GPU driverはguest memory capに含まれない。圧縮bomb、archive entry数、symlink、path traversal、duplicate path、case folding collision、整数積overflow、デコード後サイズを検査。Web/OSで厳密なプロセスメモリ上限を保証できない場合は能力を無効化するか予算を引き下げる。

## 5. テーマとデザインシステム

Theme releaseは実行コードなしのmanifest＋JSON＋content-addressed asset。built-in→ユーザー選択theme→許可済み個別設定→accessibility/user preference→保護されたtrusted controls、の決定的優先順位。overlayはセッション限定でscopeを固定し、勝手に保存しない。semantic color: background/surface/elevated/border/text/muted/accent/onAccent/success/warning/danger/focus/selection。spacing、radius、typography、density、motion、opacity、gradient、icon、背景画像はenumとbounded数値。DPI/OS text scaleを尊重する。フォントは内蔵または検疫済みローカルassetのみ、第三者の外部URLや追跡画像は読み込まない。背景ぼかしはdevice opt-inで、非対応OSはopaque fallback。テーマはshellレイアウト、認証・承認・警告の意味、権限、message内容を変更しない。

安全な組込テーマ（Light/Dark/OLED/high contrast）を常に保持。本文のcontrast目標4.5:1、large text等はWCAGの該当基準を確認。透明合成後のcontrast、focus ring、minimum hit target、reduce motionを検証。trusted warning/approvalの文字とボタンはテーマで透明化・非表示・極小化できない。プレビューは別snapshotでCancel即復元。リセットはテーマ非依存の設定/起動フラグ/キーボード操作、mobile用も確保。複数window/accountでthemeを混ぜない。release digest、互換version、last-known-goodはatomicに保存する。

## 6. AI Customization Studio（生成・更新・共有）

Tier 0: Theme JSON（コードなし）。Tier 1: UI widgets/page/dashboard/有限条件のworkflow form（コードなし）。Tier 2: WASM＋最小host API（別承認・実行環境、初期off）。tier escalationはユーザーの新規承認が必要。既存Agent Skill/Tool/MCPによる計算はTier 1から参照できるが、実行は既存Gatewayの認可対象。

例: OLEDテーマ、モデル別料金、Server RAM、Run timeline、Watch dashboard、選択した会話の要約ボタン、承認待ち一覧、Skill操作フォーム。費用や実行状態は信頼済みprojectionから取り、AIが生成した数値を実データと偽らない。API token・生のTool result・他tenant履歴は渡さない。

生成工程:
1. 自然言語要求→要件と利用可能catalog/capabilityの提示。必要最小のtierを選択。
2. modelへschema/安全なfixtureだけ供給。既存Model Gatewayの予算・token上限。出力はdraft artifact。ソース変更や依存installを勝手に行わない。
3. JSON parse/schema/graph/semantic/security lint、manifest/digest/依存検疫。Tier 2 build/testは既存Untrusted Execution VM内で固定toolchain/lockfile、network deny、unsigned immutable artifact/digest、SBOM/ライセンス確認。後述のtrusted release serviceで検疫・承認後に署名する。生成側は署名秘密を持たない。
4. synthetic dataを使う隔離preview。previewはnetwork/write/secret/device/approvalを拒否。エラーだけredactしてAIへ返す。再修正は最大3回の暫定設定・時間/費用制限、失敗後ユーザーへ報告。
5. diff（外観、機能、権限、依存、宛先、出典、対応環境、必要host version）を表示。ユーザーが明示承認して初めてinstall/activate。
6. 正常版を残したままactivation CAS。更新でcapability追加やpublisher変更があれば再承認。rollbackは現行policyで再認可し、古いsecret/grantを復活させない。
7. 実行時のtrap/timeout/過剰リソース/不正actionを記録。隔離停止・quarantine・LKGへ復帰。無効化/revoke/account switchによりqueued workとcapabilityを失効。
8. export/shareはmanifest、artifact digest、schema、provenance、licenseのみ。会話、token、local storage、private fixture、grantを既定で含めない。共有先の公開承認は生成承認とは別。公開catalogは審査、署名、撤回・失効・report mechanismを所有者と設計。

同期方針（提案）: opt-inで同期するのは検証済みのimmutable release/manifest/digest、明示選択された非秘密のテーマ・ウィジェット設定のみ。端末固有のGPU/IME設定、local paths、device bindings、private storage、credentials/grants、cache、preview fixture、LKG/crash markerは端末内に保持し、他端末で権限や自動有効化を引き継がない。同期受信は再検証・互換性確認・現在policyでの再認可を経て、競合はrevision/CASで解決する。アカウント切替で旧データへのアクセスを遮断する。

署名経路（Tier 2/公開配布時の提案）: untrusted buildはunsigned immutable artifact + digest + build provenance/SBOMを出力するだけ。信頼済みrelease serviceが検疫結果、exact digest、publisher identity、互換性、必要な承認を独立照合し、隔離された署名鍵でrelease manifestに署名する。生成AI/guest/build workerに鍵を渡さない。署名失敗・digest不一致・失効鍵は配布/activate不可。署名は安全性証明ではなく、受信側も再検証する。ローカルdata-only draftに公開署名を強制しない。

状態候補: DRAFT → VALIDATING → REJECTED or PREVIEW_READY → USER_APPROVED → INSTALLED_DISABLED → ACTIVE → DISABLED/QUARANTINED/REVOKED。updateは別candidate、current release pointerをCAS。全操作は既存Marketplace lifecycle/receipt/tenant isolationに対応付けてから契約確定。ローカルのみのテーマdraftは端末内、同期はexplicit opt-in。署名はpublisher/内容の同一性を示すだけで、安全性を保証しない。

## 7. WASM拡張の隔離とHost API

候補 [wasmi Config](https://docs.rs/wasmi/latest/wasmi/struct.Config.html)、[Store](https://docs.rs/wasmi/latest/wasmi/struct.Store.html)、[ResourceLimiter](https://docs.rs/wasmi/latest/wasmi/trait.ResourceLimiter.html)。interpreterでJIT不要、fuel/linear memory制限が可能。ただしhost callの時間、runtime自身のバグ、total process memory、GPUは別問題。Wasmtimeも候補だがJIT/サイズ/配布・iOS制約を評価し、当初は採用しない。

- No WASI by default、no filesystem/socket/clock/random/FFI/dynamic import。必要な機能はtyped host importのallowlistで、start function禁止または厳格予算。module validation/instantiation/compileも別workerで制限。memory/table/stack/recursion/fuel/instancesを制限。
- Host API: read bounded redacted projection、emit bounded UI surface、read/write private storage via quota broker、propose typed intent、subscribe enumerated events。OS/GPU/egui context/credential/HTTP clientを渡さない。guest pointer/lengthはchecked arithmetic、copy、UTF-8/JSON検証。host importはnonblockingかつ期限付き、fuelだけに依存しない。
- イベント駆動、visible/on-demand、coalescing、bounded queue、run completion後instance破棄候補。trusted UI threadで実行しない。重い計算は既存Cellへ。idle extension costを計測。
- Windows: 一般GUIと別のrestricted worker process、Windows Job Object等でprocess lifetime/CPU/memory制御、ACL/OS sandbox/egress denyを別途検証。Job Object単独をセキュリティ隔離と見なさない。workerはraw credentials/Device IPCへアクセス不可。hostとのIPCはsize/capability/session bound。異常はworker kill/replace。
- Web: 初期WASM guest無効。将来WorkerはUI応答性・terminateを助けるがorigin security boundaryではない。別origin sandbox/CSP/credential separationを検証。WebWorkerとmain threadのmemoryがプロセス隔離されるとは仮定しない。
- iOS/Android store build: 初期はTier 0/1のみ。生成WASMのダウンロード・実行機能をfeature flagだけに頼らずビルドから除外。配布審査・OS動作検証後のみ別ADR。未対応extensionには明示fallback。
- [Apple App Review Guidelines](https://developer.apple.com/app-store/review/guidelines/) 2.5.2と4.7（適用条件、native API制約、privacy等）、[Android Dynamic Code Loading](https://developer.android.com/privacy-and-security/risks/dynamic-code-loading)。動的コードの制限がある。WASM interpreterなら必ず通るという保証はない。宣言型機能も内容・配布方法を審査前に確認。iOSでJITを前提にしない。
- Revocation checkはload時、invoke時、host call時、result commit時。期限/owner/revision/policy fence。disableとin-flight result競合では現在のdenyを優先。権限なしの結果やロールバックでの旧grant復活を拒否。

## 8. 障害隔離・security threat model

「宣言型だからクラッシュしない」は誤り。rendererのpanic、OOM、stack overflow、GPU reset、OS kill、ライブラリ脆弱性、無限のhost処理、画面偽装が残る。Rustのcatch_unwindはunwind panicの一部を捕捉するだけ。abort、OOM、stack overflow、GPU/driverや全てのWeb panicを救済できない。部分描画のpanicを握り潰して不整合なegui stateを続行しない。

| 脅威/障害 | 必須防御 | 残余と復旧 |
|---|---|---|
| 巨大JSON/graph cycle/dangling refs | preparse byte/depth cap、iterative validation、expanded cost cap | invalid surfaceのみ拒否、text fallback |
| malicious renderer input | safe typed IR、bounded layout、fuzz、checked arithmetic | renderer bugは残る。trusted shell/別process recovery |
| UI spoof/phishing | provenance badge、protected auth/approval/Stop、arbitrary overlay禁止 | 内容上の詐欺は残る。信頼境界をユーザーに示す |
| prompt injection from tool/plugin | untrusted data、no executable instructions、policy gate | modelの誤判断でも副作用は独立認可 |
| path/URL/image abuse | opaque artifact refs、broker、no autoload、decoder worker | codec bugはworker隔離、external imageは明示許可 |
| memory/CPU flood | per-item/global budget、queue/rate limit、cancel | process limit/OS kill recovery |
| version skew/stale action | schema/catalog pin、revision/CAS、host-bound intent | fallback / snapshot refresh |
| tenant switch/credential theft | projection minimization、no secrets in IR、cache namespace | logout purge、revoke fence、security log |
| malicious update/supply chain | quarantine、digest、immutable source、signature/license/SBOM | compromised publisherもuntrusted、denylist |
| crash loop/startup theme failure | built-in default、startup attempt counter、safe mode before loading extensions | native launcher/OS restart, server state remains |
| disk full/power loss | atomic journal/rename/fsync where applicable、bounded storage | LKG or built-in、no partial activation |
| GPU loss/background resume | resource release/recreate、no blocking host calls | native shell restart/fallback Web client |
| side effect response lost | existing idempotency/ledger/UNKNOWN | never blind retry |

R1 recovery boundary: safe-start flag / reset入口と組込theme・最低限のchat/auth/approval/Stopは、外部theme/extension manifest、asset、動的surface、Marketplaceの初期化に依存しない。起動時にまずtrusted shellを表示し、拡張は後から有界にmountする。起動前にcandidate digestとattempt markerを原子的に保存、candidateの初回正常描画と応答を確認してからmarkerを解消し、失敗時は問題candidateをquarantineしてbuilt-inのみで再起動する。破損した設定や読み込み不能なLKGでもbuilt-inが起動できるようにする。初期版で別プロセス描画は必須にしないが、同一プロセスのOOM/abort/GPU障害からその場で復旧できるとは主張しない。独立Web fallback/再起動とserver/Device Agentの停止経路を残す。反復障害が実測される場合にrenderer/decoderのプロセス分離を評価する。

障害分離の優先順位: (1) untrusted data reject、(2) surface/worker stop、(3) trusted shell with built-in appearance、(4) restart native GUI、(5) independently served React fallback。UI core、Agent backend、Device Agentの寿命を分け、GUIが終了してもserver Runを誤取消しない。Stop機能はtrusted chromeのみで、GUIが完全停止した場合は独立Device Agentの停止経路または既存Webを使えるようにする。LKG pointerのactivation前に検証済みsnapshotを保存し、初回成功frame前に「正常」と認定しない。crash markerとconsecutive countはaccount/plugin digest単位、復帰時はgrant再評価。

## 9. プラットフォーム・アクセシビリティ

| 項目 | Windows | iOS | Android | Web |
|---|---|---|---|---|
| 描画候補 | eframe/wgpu D3D/Vulkan | Metal/winit integration PoC | wgpu Vulkan/GLES | WASM+WebGL2、WebGPU別feature |
| 入力 | IME候補window、clipboard | UIKit/keyboard composition、safe area | IME bridge、keyboard insets | hidden DOM input等の既存eframe integration、DOM fallback |
| 配布 | signed installer/update | Xcode/signing/TestFlight/review | APK/AAB signing/review | HTTPS/static asset、cache version |
| 動的extension | declarative + optional isolated WASM | declarative only first | declarative only first | declarative only first |
| secret | OS credential store | Keychain adapter | Keystore adapter | existing browser auth, no plaintext extension storage |
| offline | bounded cached views | lifecycle/OS kill recovery | same + back button | no stale account cache/Service Worker isolation |

iOS/AndroidではOSキーボード、CJK preedit/commit、変換候補位置、絵文字、RTL、選択ハンドル、copy/paste、undo/redo、multi-line、hardware keyboard、voice input、screen reader、touch scroll、rotation、safe area、large text、file picker、permission lifecycle、background/resumeを実機で検証。eguiのa11y連携はOS差がある。Web CanvasだけでDOM同等のscreen reader体験を保証しない。a11y tree、focus order、roles/labels、keyboard navigation、live statusを検証し、必要ならReact/DOMで提供。チャット本文・入力・承認が使えない場合は移行不可。

可変高さの長文chatは固定行の[ScrollArea::show_rows](https://docs.rs/egui/latest/egui/containers/scroll_area/struct.ScrollArea.html)だけでは解決しない。message ID、viewport width、font/theme revisionでheight cache、prefix sum/index、visible range＋overscan、anchor preservation。streaming中は変更messageだけMarkdown AST/layout更新。選択可能なtext/code block、copy、tables、attachments、search、paginationを検証する。UI threadで画像decode、Markdown巨大parse、ネットワーク、WASM、file I/Oを行わない。イベント駆動request_repaint、animation cap、background suspension、GPU texture/atlas上限。native/WebのSVG、charts、font glyph数をaccounting。

## 10. Performance evidence plan（すべてNOT RUN）

同機能のReact/Tauri baselineとegui prototype、可能ならFlutter/Dioxus/Slintを比較。Windows x64の実機を第一測定対象。iPhone Safari/iOS native、Android Chrome/native、Windows Edge/Firefoxでも実施。Release build、同一fixture/解像度/DPI/font/renderer/OS、測定tool/version、cold/warmを記録。PoCは同条件で最低5回、median/min/maxとraw resultsを保存。p95は十分な独立サンプル（例: launch各条件100回以上、frameは十分な連続計測と試行別集計）を得た場合だけ算出し、試行数と算出法を明記。GPU shared/dedicated memoryとCPU memoryを別計上。Windows private bytes/working set、Web browser process attribution、Android PSS、iOS footprintを同じ数値として直接比較しない。

| Scenario | Fixture | 測定/暫定目標 |
|---|---|---|
| P01 idle basic chat | 100 messages, 1 empty composer | Windows GUI process tree（GUI本体＋専用renderer/worker、WebView子process含む）のprivate working set 50–100 MiB暫定目標、同じ範囲のbaseline比30%以上削減候補、idle CPU <= 1%候補（十分な測定でp95、条件明記） |
| P02 cold/warm launch | cached/uncached | time to first interactive; p95 <= 2s cold Windows候補 |
| P03 long chat | 10k variable messages, visible bounded | p95 frame <=16.7ms on 60Hz reference hardware、scroll anchor |
| P04 streaming | 50 updates/sec fixture, coalesced | typing latency、render lag、bounded queue |
| P05 rich UI | 16 surfaces, chart/table/markdown | CPU/GPU/peak memory、fallback correctness |
| P06 theme swap | 50 repeated, backgrounds | retained resources、no leak slope |
| P07 extension churn | install/enable/disable x100, trap cases | worker exit/memory release/revocation |
| P08 soak | 2h reference, 24h before release | memory trend、queue/cache/texture counts |
| P09 Web loading | cold & cached, throttled network | compressed payload, first interaction, fonts/assets separately |
| P10 mobile | IME/open keyboard, suspend/resume x30 | footprint, battery/jank, state recovery |
| P11 adversarial limits | malformed corpus, huge image, worker hang | trusted chat/Stop remain usable, fallback |
| P12 accessibility | keyboard/screen reader/CJK | functional parity; no critical regression |

これらは目標案で、実測保証ではない。メモリ改善が足りない・IME/a11y・機能同等性が達成できないなら、eguiをoptional native clientに留めるかReactを維持する。Rust/UI共通化率だけで採用しない。

P01ではGUI本体、専用子process/worker、GPU専用・共有メモリ、独立Device Agent、Backendを別列で計測。GUI tree合計にDevice Agent/Backend/GPUを混入せず、別途クライアント全体の合計と増分を報告する。Webは共有ブラウザのbaselineとの差分を明記し二重計上を避ける。

## 11. Implementation roadmap (small PRs, maximum 3 parallel workers)

新しい実装を指示するものではなく依存順の参考。以下のUI専用Wave 0–5は既存Backend Wave 4 (#148) の番号とは独立する。各waveの完了前に次のwaveのコードを開始しない。最大3担当を並列化し、orchestratorがbaseline SHAとinterface freezeを管理する。reviewは最新同一SHA、テスト未実行ならNOT RUN。共通schema所有者を1人に固定し他担当はfixture/adapterで作業。main、#148、#112へ直接push/mergeしない。

| Wave | Workstreams (maximum 3) | Gate / deliverable |
|---|---|---|
| 0 | A egui realistic chat PoC + baseline; B iOS/Android input and accessibility spike; C existing API/UI inventory + A2UI profile mapping | real chat fixture with streaming, variable-height long history, text/code selection/copy, Japanese IME and mobile keyboard; comparable memory/latency and documented native/Web gaps; no mandatory renderer ADR until these pass or an explicit fallback is agreed |
| 1 | A shared IR/schema/validator; B React adapter + fallback; C egui catalog | freeze catalog/typed intents after A2UI mapping; shared fixtures, malformed input rejection, parity of initial components |
| 2 | A chat + REST/SSE; B theme/settings; C auth/input/a11y/recovery | usable vertical slice on first target; trusted approvals/Stop, scoped actions, reconnect, built-in safe-start, CJK and basic measurements |
| 3 | A AI generation/repair; B preview/editor; C persistent widget/Marketplace lifecycle | ephemeral UI works without install; explicit save/enable, capability scope, CAS, revoke/rollback and preview no effects |
| 4 | A Windows packaging; B iOS/Android; C Web and optimization | per-target parity, platform restrictions, signed release where applicable, independently available React fallback |
| 5 (optional) | A isolated WASM worker/ABI; B external UI protocol adapters; C catalog sharing/update | capabilities disabled until relevant tests pass; raw MCP HTML remains separate ADR; sharing/identity/signing/withdrawal only when enabled |

Wave 0 includes a minimal representative chat before framework selection, not only a toy renderer. Compare with the existing React/Tauri feature-equivalent baseline. If iOS or CJK/a11y fails, retain React/DOM or platform-native input fallback and keep egui optional; do not block the existing client. A2UI catalog, surface, binding, action and version mapping is reviewed in Wave 0 and frozen in Wave 1; reuse a constrained compatible subset where semantics fit, document divergences and fixtures, never create two competing canonical IRs. Full protocol adapters are optional Wave 5.

Within each wave, the shared contract owner publishes a minimal interface/fixture before dependent renderer tasks consume it; later tasks can start when their actual prerequisites finish, never exceeding 3 concurrent workers. Do not create blanket cross-platform CI gates for a single-platform slice. The first usable client can ship after its applicable Wave 2–4 gates, without WASM, public catalog or full protocol compatibility. No one-shot replacement of React/Tauri.

## 12. Acceptance traceability (proposed IDs, all NOT RUN)

正式REQ/TEST/SCへの割当は各owner承認後。既存IDを無断再利用しない。

| Proposed requirement | Test | 必須証拠 |
|---|---|---|
| CUI-R01 data-only IR | CUI-T01 | unknown fields/kinds/catalog、cycle、duplicate ID/key、overflow、NaN、deep graph reject |
| CUI-R02 bounded resources | CUI-T02 | fuzz/oversized compressed input、graph amplification、multi-surface aggregate cap |
| CUI-R03 streaming consistency | CUI-T03 | partial/duplicate/out-of-order patch、wrong base、reconnect→last valid snapshot |
| CUI-R04 shared render semantics | CUI-T04 | same fixture on React/egui native/wasm、action/fallback equality |
| CUI-R05 protected shell | CUI-T05 | malicious theme/UI hides or imitates approval/Stop→blocked, true controls accessible |
| CUI-R06 authority stays server-side | CUI-T06 | forged user/tenant/run/revision/approval、stale policy、direct HTTP/IPC bypass denied |
| CUI-R07 effects | CUI-T07 | replay, double click, UNKNOWN receipt, revoked capability; no second dispatch |
| CUI-R08 safe preview | CUI-T08 | preview attempts network, secret read, device action, external effect; zero allowed |
| CUI-R09 lifecycle | CUI-T09 | install not active, explicit approval, update CAS, failed validation preserves old release |
| CUI-R10 rollback/revoke | CUI-T10 | disable while in flight, account switch, rollback old grant, restart restore deny |
| CUI-R11 crash recovery | CUI-T11 | crash during activation, disk full, corrupt LKG, crash loop, safe mode, normal chat |
| CUI-R12 isolation | CUI-T12 | guest trap, loop, memory/table growth, recursion, malicious host import, timeout |
| CUI-R13 total runtime limits | CUI-T13 | worker killed on host/guest memory breach; no backend/device process loss |
| CUI-R14 supply chain | CUI-T14 | digest mismatch, zip bomb, symlink/traversal, mixed owner, unsigned release, license checks |
| CUI-R15 Japanese UX | CUI-T15 | CJK preedit/commit, cursor, selection, copy/paste, mobile keyboard, multiline |
| CUI-R16 accessibility | CUI-T16 | focus/order/labels/screen reader/text scale/contrast/reduced motion |
| CUI-R17 performance | CUI-T17 | P01–P12 raw measurements and baseline |
| CUI-R18 platform policy | CUI-T18 | iOS/Android store artifacts lack dynamic guest capability, Web fallback |
| CUI-R19 privacy | CUI-T19 | cross-tenant cache, secret-bearing projection, export, log redaction |
| CUI-R20 recovery authority | CUI-T20 | GUI process dead; independent server Task and Device Stop/recovery paths |
| CUI-R21 protocol adapters | CUI-T21 | A2UI/AG-UI fixtures, unknown MIME/version, MCP HTML disabled/text fallback |
| CUI-R22 AI repair budget | CUI-T22 | bounded retries/tokens/time, invalid generation never activates, audit evidence |

### 12.1 Test staging (no blanket early gate)

The 22 proposed acceptance IDs and 12 performance scenarios are retained as traceability, not all mandatory on every PR. A scenario can be NOT APPLICABLE only when its feature is absent/disabled; record NOT RUN otherwise. Do not require new harnesses or production VM/device/store proof to merge this research document.

| Stage | Minimum relevant checks |
|---|---|
| Wave 0 PoC | representative chat, CJK/selection/streaming and platform feasibility (T15/T16 relevant subset, P01–P04/P10/P12 subset); compare actual baseline; no production claims |
| Wave 1–2 working slice | T01–T06, T11, T15–T17, T19–T20 applicable subset; scoped projection denial, global update flood, safe-start with malformed theme, basic chat and memory smoke; T07 for any enabled effect path |
| Wave 3 feature gates | T07–T10, T14, T19, T22 relevant to enabled generation/install/update/revoke; ephemeral display without install, zero preview effects; no hidden authorization |
| Wave 4 release per target | applicable P01–P12/T17–T18, real-device UX/IME/a11y, repeated startup/resume and soak, store policy for actual distribution; 24h soak before broad release, not each commit |
| Optional Wave 5 | T12–T14/T21 plus scoped host calls, independent isolation and signing tests before enabling WASM/adapter/sharing; omit if capability not shipped |

Extend existing tests with small deterministic fixtures and direct negative cases first. Reserve large fuzz campaigns, full device matrix and long soak for release or risk-specific changes; do not substitute passing static checks for actual feature verification. If an effect-capable feature is implemented earlier, its safety gate moves with it.

Fuzz corpus (schema/graph/Markdown/asset header/IPC), property tests (validated graphs always bounded and deterministic, duplicate/replay no state advance), differential Rust/Python/TS schema tests, fault injection, e2e with fake API and real approved staging where needed. No live payment/real external sends in tests. Metrics: schema_reject_reason, surface_fallback, render_ms, node_count, queue_depth, texture_bytes, plugin_fuel/trap/timeout, activation_fail, crash_recovery, action_denied, SSE gap, IME regression, RSS/footprint. Logs omit raw chat, credentials, sensitive data and approval tokens; cardinality bounded. Security events go to existing audit owners.

## 13. Open decisions / handoff

- ADR owner: Rust client mandatory vs optional, dual renderers and migration cost. Keep Python-first.
- Contract owner: canonical IR vs A2UI subset, schema version negotiation, approval event binding, generated Rust/Pydantic/TS types; no new domain truth.
- Device owner: replace only UI adapter while preserving owner-bound IPC, signed update, native Stop and current real-device readiness gates.
- Marketplace owner: extension kind/lifecycle scope, client-only release vs server execution, consent/digest/revocation, distribution identity.
- Security owner: trusted shell boundary, preview egress, worker sandbox, process budgets, mobile policy, no cross-tenant storage.
- UX owner: CJK, web DOM/a11y fallback, content selection, theme accessibility, mobile parity.
- QA owner: baseline and benchmark methodology, independent test corpus, evidence fields and rollout thresholds.
- License owner: upstream pinned checkout, LICENSE/NOTICE for every reused file and asset, transitive audit (cargo-deny/audit, SBOM), distribution conditions; no third-party code copied in this PR.

## 14. Evidence ledger and limitations

Evidence classes: SOURCE_READ (retrieved source/document), DOC_READ (public official documentation), SEARCH_EXCERPT (partial source match), PROPOSED (our design), NOT_RUN (no execution). Sections 1–2 distinguish observations from proposals. Upstream links to moving main are accompanied by observed blob/HEAD where obtained; re-fetch at pinned SHA before porting. The public web staging URLs for Chromaforge were unavailable, so main files were obtained via GitHub connector. Serein manifest confirms a patched egui fork; do not assume stock egui achieves identical UI. No upstream build, benchmark, fuzz, security isolation, mobile device or store review was executed. No complete Wave 4 diff audit or full dependency/license audit. R1 design corrections P1-01..04 and P2-01..07 are incorporated as proposals, not implemented or verified. This is a research reference and decision framework, not a claim of implementation, complete upstream parity, guaranteed performance, guaranteed sandbox safety, or App Store approval.

Acceptance for this research PR: documentation-only diff, source references and evidence limits explicit, no change to existing canonical contract or implementation. Subsequent PoC decides whether to proceed. The key invariant is that AI-generated presentation cannot acquire authority or render the essential client unrecoverable; the latter requires isolation and recovery tests, not merely JSON.

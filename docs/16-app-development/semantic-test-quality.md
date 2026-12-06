# Semantic Test Quality (ntlint) — 後期ロードマップと受信Adapter

> 2026-12-01 update: main `401e3804df34f036503adb12fef416a7fa343248` を取り込み、0.1.1 と依存を lock した合成サンプルのローカル dry-run fixture を追加。実行統合は引き続き **Unavailable**。以下の旧PR状況は当時の記録。

固定対象 `noul-testlint` 0.1.1 の npm tarball integrity は `sha512-z3UvhwL0sye94h8qJuPnYmSamnm2PC3PLTuD80I5noE62ioNQYxSmpVw55BASJNf/QiJY134TlxFYmgnwkoFXA==`。fixture lockfile は全依存の integrity を含むが、Cell image の digest や実行時の認証ではない。Node 26.13.0 / Windows の合成データで dry-run を実行し、1 test・5 questions を確認。コマンドは `backend/packages/development/scripts/ntlint_cell_fixture/README.md` に記載する。実 Cell は Docker daemon が利用できず未検証。

上流 `client.ts` の正式クライアントは Typesafe の `/v1/systemone` を使い、一般的な OpenAI 互換 API への対応は確認できない。CLI の dry-run は JSONL ではなく概算テキストを出し、出力価格は丸められるため費用上限の強制に使えない。既存 SCIP capture は `index.scip` 固定であり、Supervisor の隔離された network namespace から Typesafe への認可済み transport も未接続。実スキャン、実 Cell の report capture、Adaptive Testing、UI は未実装。

`ntlint_recipe.py` は投影 manifest 内の明示ファイルだけを選ぶ offline dry-run の argv と digest を構築する。ディレクトリ・未知拡張子・option 注入・重複・範囲外ファイル・入力サイズ超過は拒否し、cache と動的 package 取得を使わない。recipe の構築自体は Cell、manifest、image の認証でも実行権限でもない。

`ntlint_dry_run.py` は 0.1.1 の dry-run 表示を型付き概算として読み、異常終了・timeout・欠落・切り詰め・対象ファイル数の不一致を拒否し、0 tests を `NO_TESTS` とする。実 CLI の出力で確認済み。出力そのものの認証は行わず、丸められた価格と概算 token 数は支出上限の強制には使えない。recipe は command authority の上限に加え、より厳しい `sandbox_exec` Tool Schema の 64 引数（対象ファイルは最大55）にも合わせる。

同日後続の WSL Docker fixture では、合成 Git snapshot を Source Broker で投影し、既存 Supervisor の network namespace・read-only source と固定 recipe で実 dry-run が正常終了した。署名済み command receipt の stdout digest は合成入力について別途得た CLI 出力と一致した（`tests/test_command_supervisor_fixture.py`、1 passed）。既存 command receipt は stdout を返さず digest のみ保存し、テストは合成 grant と仮の image digest を使用するため、canonical DB admission、見積もりの製品への受渡し、実 Provider、分離 VM や本番 attestation の検証ではない。以前の Docker unavailable 記録は Windows 側の観測であり、WSL 側では実行できた。recipe は Cell の Landlock 下で Node を起動するため `--openssl-config=/dev/null` を固定する。

後続 fixture は、既存 command receipt の署名と stdout digest を検証した上で、厳格な dry-run 見積もりを受信する opt-in transport を試験する。テストでは改ざん、別 owner、別 commit、別 argv を拒否する。Node と ntlint package 全体を読み取り専用 filesystem 上で測定し、指定 digest と比較するが、kernel、shared library、VM image の attestation ではない。この経路は test/development 専用で、Development API/UI には未接続。診断を既存 required gate として数えてはいけない。

さらに `dispatch_command` / `ExecutionLifecycle` の明示的な dry-run 選択肢を追加し、署名済み envelope の検証後に既存の scoped command receipt transaction で保存・再取得する。通常 receipt reader はこの envelope を拒否するため test/gate receipt として扱えない。実 CLI・合成 Source Broker・Supervisor・一時 PostgreSQL を結ぶ opt-in E2E は 1 passed、ゼロテストを `NO_TESTS` として再取得した。DB単体の合成結果テストも 2 passed。試験は仮 grant と Docker の共有 kernel を用い、本番 VM、Provider、実スキャン、API/UI、Adaptive Testing への統合を証明しない。通常の運用設定では ntlint 経路は有効化されない。

Broker に `ntlint-selected-v1` 投影を追加した。Python、JavaScript/TypeScript、Rust、Go の明示ファイルのみを選び、選択ポリシーと正確な集合を manifest digest に束縛し、既存の完全な Git tree proof と照合する。既存 SCIP の Python 全投影と digest は維持し、新投影を通常 command や SCIP receipt に流用させない。実 CLI の隔離 dry-run fixture は4言語の4テストを検出し、選択外ファイルを投影しない。選択 policy の canonical DB + Broker + Supervisor E2E も実施したが、すべて合成 source・test/development であり、秘密が含まれない保証や外部送信の承認ではない。

固定 CLI をネットワーク遮断コンテナ内の合成 Provider に接続し、実 JSONL の5候補を既存 parser で読めることと、合成 401 を不完全とすることを確認した（2 passed）。実 Typesafe API の検証ではない。`MultiReviewerRunner` には同一 commit の完全な `NtlintReport` を任意に受け取る reviewer 接続点を追加し、未提供・不完全・stale・取得失敗時は従来の独立レビューに戻す。通常の test receipt と三者レビューの gate は変更しない。この loader は認証済み Artifact を検証・取得する信頼済み実装を必要とし、現時点では実サービスに接続されていない。

既存の暗号化 Execution Artifact Store に ntlint 専用 AAD を追加し、別種 Artifact と暗号学的に分離した。test/development 専用 verifier は canonical execution binding、固定 scan recipe、署名済み command receipt、stdout digest、対象ファイル・SHA・不完全結果・申告 usage の事後上限を検査し、候補のみを返す。scoped DB fetch と現在の snapshot を再確認する loader を reviewer 接続点に渡せる。合成 Provider による実 CLI 出力を使用し、合成署名の Artifact を一時 PostgreSQL に暗号化保存して parser → 3人の mock reviewer まで通す試験は 1 passed、必須テストなしでは gate が閉じたままと確認した。これは real Provider、実 Cell receipt、認可済みの外部送信、送信前の token/費用強制を検証しない。現在 Source Broker は scan recipe を拒否し、本番向け ntlint Artifact は無効である。

`ntlint.scan` の予約済み Tool Schema と開示要求 builder は project、workspace、snapshot、commit、対象ファイル、Provider、arm、入力量、token/費用/時間上限、recipe/toolchain/image digest を既存 Tool Intent の request hash に束縛する。認証済み owner の承認画面は `bare` でもテスト本文が外部送信される旨と全対象ファイル・上限を表示する。現時点で Tool はどの model profile にも公開せず、入口や egress destination を登録しない。承認 API も `APPROVED` を `NTLINT_UNAVAILABLE` で拒否し、拒否操作のみ可能。これは事前承認の準備であり、budget reservation、資格情報、Sentinel 通信、実スキャンを実装・承認したものではない。

Adaptive Testing は高速テスト成功後、任意に設定された信頼済み診断または scoped Artifact loader から同一 commit の候補を取得できる。未設定・失敗・不完全・古い結果を診断完了とせず、診断結果は必須テストや独立 Review の代替にならない。実行・認可を提供する callback は未構成であり、これは live scan の有効化ではない。

単発送信部品は Typesafe の固定 `/v1/systemone` と既存 Sentinel forward proxy を使い、request body の schema・digest、Credential Broker の owner/version、必須の外部 Authority による承認・予算予約と send fence を要求する。通信後の切断・異常応答・制限超過は UNKNOWN とし、自動再送しない。実際の永続 Authority、Cell bridge と production Credential Broker は未接続で、Tool の egress も未登録。合成 Authority/資格情報/proxy の試験と、実 Sentinel が未認可送信を拒否する DB 試験を実施したが、実 Provider 通信は未実施。公式 [OpenAPI](https://api.typesafe.ai/openapi.json) の `SystemOneRequest`（2026-12-01確認）には入力 token や費用の hard cap 指定項目がなく、`usage` は応答後に返る。概算で事前の強制上限を保証しないため、Provider 契約で保証できる上限と永続 reservation が得られるまで実送信を有効にしない。価格等は [公式料金情報](https://help.typesafe.ai/articles/5187202169-how-much-does-jev-cost) を実行時に再確認する。

2026-12-02 の [API キー公式説明](https://help.typesafe.ai/articles/8310295754-who-can-create-and-manage-api-keys) でもキー単位の支出上限は設定できない。固定 scan recipe は `--cache none` のため、完了した非空レポートに cache hit、0 requests、0 input tokens がある場合は Artifact を拒否する。これは事後検証であり、送信前の上限や通信の証明ではない。Source Broker はデフォルトで scan を拒否し、明示的な test profile の fixture だけが固定 scan recipe を登録できる。

CLI の model は `jev-latest` alias で、公式 response の `model` は alias と異なる場合がある。単発送信部品は実際の response model を Authority へ渡し、許容 model と料金上限を照合できない settlement は UNKNOWN にする契約とする。実際の永続 Authority・料金照合・固定 model 保証は未実装。

上流 CLI の `JevClient` は 429 と transient エラーを内部再試行する。単発送信部品が再試行しなくても CLI 側の再試行は残るため、Cell bridge は UNKNOWN 時に worker を停止し、同一効果の再送を永続 fence で拒否しなければならない。本番 bridge と永続 fence は未実装。

test-only fixture では、固定 CLI の `fetch` を接続済み Unix socket の framed bridge に限定する runner を追加した。資格情報は Cell に渡さず、障害時は汎用の非再試行応答と revocation で process group を停止する。実 CLI → Supervisor → socket → 単発送信部品 → 合成 Credential Broker／Sentinel／proxy → JSONL と、通信結果 UNKNOWN 時の停止を network-none Docker で確認した（2 passed）。Supervisor の descriptor 引渡しは test profile 専用で RPC から指定できず、通信相手・VM 間 channel の認証、canonical approval、永続 budget/replay fence、実 Provider は未接続。この試験を production scan と見なさない。

Source Broker の署名済み ticket と実行 binding から導出する専用鍵で、既存 RPC の MAC・nonce を使う順序付き channel を追加した。改ざん、別 session、順序違反、nonce replay、偽 response、失効、同時要求を拒否する。Client と execution dispatcher は相互 TLS と検証済み peer を既定で要求し、平文は明示的な test fixture のみ許可する。DB の一回限りの session 消費を dispatcher に接続し、ローカル TLS と DB fixture で検証した。VM 間の証明書配備・接続、canonical disclosure/budget authority、実 Provider は未接続。

上流 0.1.1 の [run.ts](https://github.com/L4Ph/ntlint/blob/b8b80dc4e14d6399a86842760b33befde8fcb0ae/packages/core/src/run.ts) と固定 npm package は、`file` arm の cache key にはファイル全文を使う一方、実 request の `state` を空文字にしている。ネットワーク遮断下の合成 Provider でも `bare` と `file` の両方でこれを観測し、両方がテスト本文を `questions` に含むことを確認した。文書・意図と実装の差異であり、実装全文が送られると断定できず、上流仕様どおりの文脈付き解析も確認できない。将来の修正や test 内の実装内容に備え、`file` 承認は実装ソースを含み得る広い開示範囲を維持する。

> 2026-11-17: Slice 0 / Read-only code only / **NOT RUNTIME-INTEGRATED** / Non-blocking。
> DEV-07 Review、DEV-14 Adaptive Testing、CHAT_03/09/11の補助。新しいDEV-ID/Tool権限/DB/API/必須CI Gateは追加しない。

## 調査（upstream 0.1.1）

- 公式情報: https://github.com/L4Ph/ntlint （README、docs/design.md、packages/cli/src/main.ts、packages/core/src/report.ts、gate.ts）。
- npmは noul-testlint、CLIは ntlint、Node >=24、MIT。JavaScript系、Python、Rust、Goに対応するテスト構文抽出。
- 17ルール中、自前でfitted cutoff = 0、borrowed = 5、placeholder = 12。検出結果を**確定バグやP0/P1と扱わない**。
- CLIは JSONL が既定。finding行の後にsummary行。--format jsonは異なる構造。complete:false、missing>0、failures>0、exit 2は不完全。--fitted-onlyは現時点でルールが0になりexit 2。
- --dry-runはAPI不要で費用概算のみ。**実スキャンの既定 --arm file は実装ファイルも外部モデルに送る**。--arm bareでもテスト本文を外部送信する。どちらも個別同意が必要。
- .test-lint/cache.jsonはワークスペースへ書き込まれる。依存・pluginはCell外で起動しない。Pythonのテスト発見についてupstream設計書にpytestとの一致未検証とある。
- このツールはpytest、Ruff、mypy、mutation testing、独立3AI reviewer、既存required gateの代替ではない。

## 今回追加するもの

backend/packages/development/src/aiagent_development/ntlint_report.py:
- ntlint 0.1.1 JSONLを**純粋なPython関数**で解析。認証済みCell artifactを渡せるようになるまで呼び出しはしない。
- trusted ownerが与えたsource_shaとexpected_shaの一致を要求。JSONL本文内のSHAやLLMの自己申告を権限にしない。現段階でowner認証/Artifact transportは未実装。
- 承認済み対象ファイルを `allowed_paths` に必須指定し、範囲外の指摘を拒否する。呼出元はこの集合を認証済み実行・承認から取得する必要がある。
- サイズ・レコード数・Path・行番号・数値・集計整合・完全性をチェック。欠落はInvalidEvidenceまたはINCOMPLETE。0テストはNO_TESTS。NO_CANDIDATESは合格証明ではない。
- 返すのはrule / file / line / severity / scoreと実行集計のみ。非信頼のsubject・docs・任意テキストを構造化findingに転記しない。
- subprocess、Node依存、外部API送信、データベース、Gateway、Runtime Cell、release gate、review receipt、CI設定は変更しない。

### ntlint 0.1.1 JSONL形式の厳格な受入（2026-11-17レビュー対応）

- finding 14フィールドとsummary 12フィールドを現行0.1.1の既定JSONL出力に合わせて固定する。重複JSONキー・未知キー・不足キーを拒否する。上流の形式が変わった場合にはversion pinとfixtureを同時更新する。
- finding: type, ruleId, docs, severity, messageId, file, line, endLine, subject, subjectSource, value, at, margin, confidence。summary: type, verdicts, reported, candidates, unsure, missing, requests, inputTokens, usd, cached, failures, complete。
- 集計分類は互いに排他的: reported + missing + unsure <= verdicts。閾値未満の診断は未報告のため等号を要求しない。candidates数は実際のcandidate finding数に一致させる。
- requestsとcachedを含む全summary数値を型・範囲検査する。返さないfinding補助フィールドも形式検査するが、subject/docsは依然として戻り値へ含めない。検出結果はコード品質の確定判定ではない。
- float変換時のOverflowError/ValueError、UnicodeのUTF-8変換失敗、重複キーはInvalidEvidenceで拒否する。Git SHAは既存のaiagent_development.contracts.require_sha()を使用して40桁と64桁を受理する。
- SHA一致は認証済みArtifactである証明ではない。外部API実行・Cell経由の取り込みは未実装、既存DEV-07/14の合否Gateは変更しない。
## 将来の実行統合に必要な順序

1. PR #110のDEV-13と共有する**認証済みsource+artifact broker**、実際のVM/Cell隔離、lease/Goal/policy/revoke連動の完成。SCIP indexerのB2は現時点PARTIALで、独自経路で迂回しない。
2. Tenant/Project/immutable commitに対する明示opt-in、送信してよいソース範囲・機密検査・撤回・TTLとトークン/ドル/時間上限。bareでも外部送信することを説明。
3. npm version+lock+digestの固定、Node >=24と依存を固定Cell imageへ。実行中のnpx package取得/postinstall不可。外部pluginは非信頼扱い。
4. Typesafe AI API宛てのTLS egressは既存Sentinel/Gatewayの認可・Permit・実送信を経由。Tool HTTPS CONNECT拒否を迂回しない。未対応ならBLOCKED。
5. SHA、tool version、runtime digest、input scope、receipt/artifact digestを記録し、現在のHEAD/Goal/lease/policyと再照合。Cacheはtenant+source SHAで隔離し、private codeやAPI keyをログに出さない。
6. DEV-14 FAST_FEEDBACKの任意diagnosticとして起動し、DEV-07の独立reviewへ**候補**として渡す。候補の自動修正・自動merge・P0/P1昇格は禁止。必要なテストの実行と独立reviewは従来どおり。
7. Python/JavaScript/Rust/Goのtest discovery vs runner、canary、false positives/negatives、安定性、実費、失効・中断・partial・secret漏洩の負例を実測してからlimited beta。

## 受入追跡（今回のSlice）

- NTL-T01: 正常候補を読み、独立Review/RequiredGateへ昇格しない。
- NTL-T02: missing、failures、unsure、zero-test、異常exitをcleanとしない。
- NTL-T03: stale SHA、unsafe path、偽summary、NaN、過大出力を拒否。
- NTL-T04: 非信頼のsubjectやdocsを転送しない。
- NTL-T05: Developmentのisolated Python tests/CIを検査。実ntlint/API/VM実機はNOT RUN。

## 既存オープンPRとの非干渉（2026-11-17）

- #110 https://github.com/choko510/aiagent-md/pull/110 : DEV-13 SCIP実行系 (Draft)。factory/workflow/code_intelligence/sandbox/既存テストに一切触れない。Runtime Ownerの権限を先取りしない。
- #111 https://github.com/choko510/aiagent-md/pull/111 : UI/Auth/通知 (Ready for review、2026-11-17確認)。API/Web/DB/workflowsに触れず、現行UIの実装済み前提を置かない。
- 本PRはmain 69404bb2fd067d048b1735ca801fa0db9dc4006e から分岐し、**Draft / mergeしない**。両PRの将来の統合後はその新しいSHAで再検証する。

受信Adapterだけでは、本番でのntlint実行、外部API安全性、全ソース検査や検出精度を実証しない。実行統合は上記権限を満たした後続PRで行う。

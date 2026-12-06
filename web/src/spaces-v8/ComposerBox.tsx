import { type DragEvent, useRef, useState } from "react";
import type { ComposerBoxProps } from "./componentContracts";

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function statusLabel(status: ComposerBoxProps["attachments"][number]["status"]): string {
  switch (status) {
    case "queued":
      return "待機中";
    case "uploading":
      return "アップロード中";
    case "verifying":
      return "検証中";
    case "uploaded":
      return "添付完了";
    case "failed":
      return "失敗";
    case "cancelled":
      return "キャンセル";
  }
}

export default function ComposerBox({
  draftKey,
  draftText,
  onDraftChange,
  selectedModel,
  onSelectModel,
  models,
  gatewayConnected,
  attachments,
  multimodalEnabled,
  multimodalDisabledReason,
  onAddFiles,
  onRetryAttachment,
  onCancelAttachment,
  onRemoveAttachment,
  sending,
  centered = false,
  placeholder,
  onSubmit,
}: ComposerBoxProps) {
  const isComposingRef = useRef(false);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [dragOver, setDragOver] = useState(false);

  const hasUploadingAttachment = attachments.some(
    (a) => a.status === "queued" || a.status === "uploading" || a.status === "verifying",
  );
  const hasUploadedAttachment = attachments.some((a) => a.status === "uploaded");
  const canSubmit =
    !sending && !hasUploadingAttachment && (draftText.trim().length > 0 || hasUploadedAttachment);

  const hasModels = gatewayConnected && models.length > 0;

  const triggerSubmit = () => {
    if (!canSubmit) return;
    void onSubmit();
  };

  const handleDragOver = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    if (!multimodalEnabled) return;
    if (!dragOver) setDragOver(true);
  };

  const handleDragLeave = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
      setDragOver(false);
    }
  };

  const handleDrop = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    setDragOver(false);
    if (!multimodalEnabled) return;
    if (e.dataTransfer?.files && e.dataTransfer.files.length > 0) {
      onAddFiles(e.dataTransfer.files);
    }
  };

  return (
    <div
      className={`v8-composer-wrap ${centered ? "is-centered" : "is-docked"}`}
      data-testid="v8-composer-wrap"
    >
      <div
        className={`v8-composer ${dragOver ? "is-dragover" : ""}`}
        data-testid="v8-composer"
        onDragEnter={handleDragOver}
        onDragOver={handleDragOver}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
      >
        <input
          ref={fileInputRef}
          type="file"
          multiple
          className="v8-sr-only"
          aria-hidden="true"
          tabIndex={-1}
          disabled={!multimodalEnabled}
          data-testid="v8-file-input"
          onChange={(e) => {
            if (e.target.files && e.target.files.length > 0) {
              onAddFiles(e.target.files);
            }
            e.target.value = "";
          }}
        />

        {attachments.length > 0 && (
          <div className="v8-attachments-list" data-testid="v8-attachments-list">
            {attachments.map((att) => {
              const pct = Math.max(0, Math.min(100, Math.round(att.progressPct)));
              const inFlight =
                att.status === "queued" || att.status === "uploading" || att.status === "verifying";
              const retryable = att.status === "failed" || att.status === "cancelled";
              return (
                <div
                  key={att.localId}
                  className={`v8-attachment-card status-${att.status}`}
                  data-testid={`v8-attachment-${att.localId}`}
                >
                  <div className="v8-attachment-head">
                    <span className="v8-attachment-name" title={att.fileName}>
                      {att.fileName}
                    </span>
                    <span className="v8-attachment-meta">
                      {formatBytes(att.sizeBytes)} · {statusLabel(att.status)} ({pct}%)
                    </span>
                  </div>

                  <div
                    className="v8-attachment-progress-track"
                    role="progressbar"
                    aria-label={`${att.fileName} アップロード進捗`}
                    aria-valuemin={0}
                    aria-valuemax={100}
                    aria-valuenow={pct}
                  >
                    <div
                      className="v8-attachment-progress-fill"
                      style={{ width: `${pct}%` }}
                    />
                  </div>

                  {att.errorMessage && (
                    <div className="v8-inline-error" role="alert">
                      {att.errorMessage}
                    </div>
                  )}

                  <div className="v8-attachment-actions">
                    {retryable && (
                      <button
                        type="button"
                        className="v8-pill-btn"
                        data-testid={`v8-attachment-retry-${att.localId}`}
                        onClick={() => onRetryAttachment(att.localId)}
                      >
                        再試行
                      </button>
                    )}
                    {inFlight && (
                      <button
                        type="button"
                        className="v8-pill-btn"
                        data-testid={`v8-attachment-cancel-${att.localId}`}
                        onClick={() => onCancelAttachment(att.localId)}
                      >
                        キャンセル
                      </button>
                    )}
                    <button
                      type="button"
                      className="v8-pill-btn"
                      data-testid={`v8-attachment-remove-${att.localId}`}
                      onClick={() => onRemoveAttachment(att.localId)}
                    >
                      削除
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}

        <textarea
          id="v8-composer-input"
          data-testid="v8-composer-input"
          aria-label="メッセージ入力"
          placeholder={
            placeholder ??
            "メッセージを入力 (Enterで送信 / Shift+Enterで改行 / IME変換中のEnterは送信しません)"
          }
          rows={centered ? 3 : 2}
          value={draftText}
          disabled={sending}
          onCompositionStart={() => {
            isComposingRef.current = true;
          }}
          onCompositionEnd={() => {
            isComposingRef.current = false;
          }}
          onChange={(e) => onDraftChange(draftKey, e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              if (
                isComposingRef.current ||
                e.nativeEvent.isComposing ||
                e.keyCode === 229
              ) {
                return;
              }
              if (!e.shiftKey) {
                e.preventDefault();
                triggerSubmit();
              }
            }
          }}
        />

        <div className="v8-composer-row">
          <div className="v8-composer-controls">
            <button
              type="button"
              className="v8-pill-btn v8-attach-btn"
              data-testid="v8-attach-btn"
              disabled={!multimodalEnabled || sending}
              title={
                multimodalEnabled
                  ? "ファイルを添付 (ドラッグ＆ドロップ可)"
                  : multimodalDisabledReason ?? "マルチモーダル添付は現在無効です"
              }
              onClick={() => fileInputRef.current?.click()}
            >
              📎 添付
            </button>

            <select
              className="v8-model-select"
              data-testid="v8-model-select"
              aria-label="使用モデル"
              disabled={!hasModels || sending}
              value={hasModels ? selectedModel : ""}
              onChange={(e) => onSelectModel(e.target.value)}
            >
              {!hasModels ? (
                <option value="">Gateway未接続 / モデル未設定</option>
              ) : (
                <>
                  {!selectedModel && <option value="">モデルを選択...</option>}
                  {models.map((item) => {
                    const disabled = !item.selectable || !item.enabled;
                    const suffix = disabled
                      ? ` (${item.reason || item.status || "利用不可"})`
                      : "";
                    return (
                      <option key={item.model} value={item.model} disabled={disabled}>
                        {item.model}
                        {suffix}
                      </option>
                    );
                  })}
                </>
              )}
            </select>
          </div>

          <div className="v8-composer-submit-group">
            {!multimodalEnabled && multimodalDisabledReason && (
              <span
                className="v8-composer-hint"
                data-testid="v8-multimodal-disabled-reason"
              >
                {multimodalDisabledReason}
              </span>
            )}
            <button
              type="button"
              className="v8-send-btn"
              data-testid="v8-composer-send"
              disabled={!canSubmit}
              onClick={triggerSubmit}
            >
              {sending ? "送信中..." : "送信"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

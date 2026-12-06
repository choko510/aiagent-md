import type { TaskState, TaskV1 } from "./generated/domain";

export type SessionInfo = {
  authenticated: boolean;
  authMode?: "session" | "bearer";
  tenantId?: string;
  userId?: string;
  workspaceId?: string;
  csrfToken?: string | null;
  expiresAt?: string;
};

export type TaskSummary = {
  id: string;
  state: TaskState;
  profile: string;
  goalRevision: string;
  goalSummary?: string;
  activeRunId: string | null;
  runState: string | null;
  deadlineAt?: string | null;
  createdAt: string;
  updatedAt: string;
};

export type TaskListResponse = {
  schemaVersion?: string;
  items: TaskSummary[];
  total?: number;
  limit?: number;
  offset?: number;
  hasMore?: boolean;
  nextOffset?: number | null;
};

export type ApprovalRow = {
  id: string;
  tool: string;
  summary: string;
  decision: string;
  requestSha256: string;
  recordVersion: string;
  goalRevision: string;
  disclosure?: Record<string, unknown> | null;
  actionAvailable?: boolean;
  expiresAt?: string | null;
  expired?: boolean;
  requestedAt?: string | null;
  decidedAt?: string | null;
  riskClass?: string | null;
  safeArguments?: Record<string, unknown> | null;
};

export type ModelAttemptUsageItem = {
  id: string;
  runId: string;
  stream: string;
  model: string;
  provider: string | null;
  admitted: boolean;
  cached: boolean;
  status: string;
  reasonCode: string | null;
  usageQuality: "MEASURED" | "ESTIMATED" | "UNKNOWN";
  inputTokens: number | null;
  outputTokens: number | null;
  estimatedCostMicroUsd: number | null;
  providerAttempts: number;
  createdAt: string;
  finishedAt: string | null;
};

export type TaskUsageProjection = {
  currency: string;
  totalInputTokens: number;
  totalOutputTokens: number;
  estimatedCostMicroUsd: number | null;
  hasUnknownUsage: boolean;
  qualityCounts: {
    MEASURED: number;
    ESTIMATED: number;
    UNKNOWN: number;
  };
  attempts: ModelAttemptUsageItem[];
};

export type ModelCatalogCapabilities = {
  text: boolean;
  tools: boolean;
  streaming: boolean;
  structuredOutput: boolean;
  image: boolean;
  reasoning: boolean;
  embedding: boolean;
  maxContextChars: number;
  maxContextTokens: number | null;
  maxOutputTokens: number;
  outputLimitParam: string;
  thinkingParam: string | null;
  verified: boolean;
  verificationStatus: string;
};

export type ModelCatalogItem = {
  model: string;
  enabled: boolean;
  revision: string;
  status: string;
  reason: string;
  selectable: boolean;
  externalRecipient: boolean;
  capabilities: ModelCatalogCapabilities | null;
  rate: {
    configured: boolean;
    currency?: string;
    inputMicroUsdPer1M?: number;
    outputMicroUsdPer1M?: number;
    observedAt?: string | null;
    source?: string | null;
  };
};

export type ModelCatalogResponse = {
  schemaVersion: string;
  gatewayConnected: boolean;
  profile: string;
  catalogRevision: string;
  reason?: string;
  models: ModelCatalogItem[];
};

export type FullTaskView = {
  id: TaskV1["id"];
  state: TaskV1["state"];
  profile?: string;
  goalRevision: TaskV1["goalRevision"];
  recordVersion: TaskV1["recordVersion"];
  deadlineAt?: string | null;
  createdAt?: string;
  updatedAt?: string;
  goalText?: string | null;
  goalRevisions?: Array<{
    revision: string;
    goalText: string;
    createdAt: string;
  }>;
  budget?: {
    tokenBudget: number | null;
    tokensUsed: number | null;
    maxModelCalls: number | null;
    modelCalls: number | null;
  };
  run: {
    id: string | null;
    state: string | null;
    attemptNo: number | null;
    leaseEpoch: string;
    headRevision: string;
    allowedModels?: string[];
    result: string | null;
    errorCode: string | null;
  };
  approvals: ApprovalRow[];
  effects: Array<{
    id?: string;
    tool: string;
    status: string;
    riskClass?: string | null;
    updatedAt?: string | null;
  }>;
  usage?: TaskUsageProjection;
};

export type ModelHealthProvider = {
  providerId: string;
  kind: string;
  configured?: boolean;
  enabled?: boolean;
  status: string;
  reason?: string | null;
  circuitBreaker?: string;
  consecutiveFailures?: number;
};

export type ModelHealthResponse = {
  schemaVersion: string;
  gatewayConnected: boolean;
  profile: string;
  mode: string;
  status: string;
  reason?: string | null;
  providers: ModelHealthProvider[];
};

export type ResourceProjection = {
  schemaVersion: string;
  resourceProfile: string;
  securityProfile: string;
  pressureLevel: string;
  draining: boolean;
  blocked: boolean;
  blockReason: string | null;
  recovery: {
    status: string;
    action: string | null;
    retryAfterSeconds: number | null;
    lastRecycleAt: string | null;
    recycleCount: number;
  };
  memory: {
    currentBytes: number | null;
    maxBytes: number | null;
    usageRatio: number | null;
    budgetMib: number;
    source: string;
    processRssBytes: number | null;
    processPssBytes: number | null;
    oomEvents: number | null;
    oomKillEvents: number | null;
  };
  process: {
    openFds: number | null;
    fdLimit: number | null;
    childProcesses: number | null;
    threads: number | null;
  };
  pools: {
    dbPoolMax: number;
    checkpointerPoolMax: number;
  };
  admission: Record<string, { active: number; limit: number; perOwnerLimit: number; queued: number }>;
  leakMonitor: {
    suspected: boolean;
    reason: string | null;
    baselineRssBytes: number | null;
    latestIdleRssBytes: number | null;
    jobsProcessed: number;
  };
  feasibility: {
    feasible: boolean;
    requiredMib: number;
    observedMib: number | null;
    recommendedProfile: string;
    action: string;
    reason: string;
  };
};

export type SystemFeatureStatus = {
  feature: string;
  envFlag: string;
  enabled: boolean;
  state: string;
  reason: string;
  productionAllowed: boolean;
  authorizesExecution: false;
};

export type SystemStatusResponse = {
  schemaVersion: string;
  profile: string;
  environmentLabel: string;
  isProduction: boolean;
  authorizesExecution: false;
  operatorControlsAvailable: false;
  schema: {
    dbReachable: boolean;
    appSchemaVersion: number;
    schemaVersion: number | null;
    minCompatibleWriter: number | null;
    restoreIncarnation: number | null;
    dispatchPaused: boolean | null;
    compatible: boolean;
    reason: string;
  };
  resources: ResourceProjection;
  models: ModelHealthResponse;
  features: SystemFeatureStatus[];
  step4Capabilities: CapabilityItem[];
  workers: {
    eventWorkers: Array<{
      workerId: string;
      processRole: string;
      mode: string;
      lastHeartbeatAt: string | null;
      lagSeconds: number;
      pendingCount: number;
      deadLetterCount: number;
      processedCount: number;
      errorCount: number;
      lastError: string | null;
    }>;
    runningCount: number;
    degradedCount: number;
    stoppedCount: number;
  };
  recoveryHints: Array<{
    component: string;
    state: string;
    reason: string;
    remediation: string;
  }>;
};

export type BrowserSessionItem = {
  id: string;
  taskId: string;
  runId: string;
  state: string;
  mode: string;
  generation: number;
  goalRevision: string;
  leaseEpoch: string;
  currentUrl?: string | null;
  takeoverReason?: string | null;
  hasStorageState?: boolean;
  updatedAt: string;
};

export type BrowserObservation = {
  sessionId: string;
  taskId: string;
  runId: string;
  state: string;
  mode: string;
  generation: number;
  currentUrl: string | null;
  takeoverReason: string | null;
  observation: string;
  truncated: boolean;
  observedAt: string | null;
  observeOnly: true;
};

export type LiveObserveState =
  | "UNAVAILABLE"
  | "CONNECTING"
  | "LIVE"
  | "STALE"
  | "PRIVACY_BLOCKED"
  | "DISCONNECTED"
  | "ENDED";

export type LiveObserveTab = {
  tabId: string;
  title: string;
  safeOrigin: string | null;
  active: boolean;
  pageGeneration: number;
};

export type LiveObserveStatusResponse = {
  schemaVersion: string;
  sessionId: string;
  taskId: string;
  runId: string;
  observationAvailable: boolean;
  blockReason: string | null;
  state: string;
  mode: string;
  sessionGeneration: number;
  tabs: LiveObserveTab[];
  activeTabId: string;
  supportedTransports: string[];
  observeOnly: true;
};

export type CreateLiveObservationResponse = {
  schemaVersion: string;
  subscriptionId: string;
  sessionId: string;
  tabId: string;
  sessionGeneration: number;
  pageGeneration: number;
  transport: "ws_frames";
  subprotocol: string;
  wsPath: string;
  ticket: string;
  expiresAt: string;
  observeOnly: true;
};

export type MemoryItem = {
  id: string;
  recipient: string;
  consentBasis: string;
  observedAt: string;
  expiresAt: string;
  revision: number;
  revoked: boolean;
  sourceArtifactRef: string;
  projectionArtifactRef: string | null;
};

export type MemoryRevisionItem = {
  revision: number;
  changeKind?: string;
  recipient: string;
  consentBasis?: string;
  observedAt?: string;
  expiresAt: string;
  revokedAt?: string | null;
  actorUserId?: string;
  recordedAt?: string;
  editedAt?: string;
};

export type ConsentItem = {
  recipient: string;
  consentBasis: string;
  granted: boolean;
  recordVersion: number;
  grantedAt: string;
};

export type ContextPolicyItem = {
  recipient: string;
  model: string;
  enabled: boolean;
  semanticVerifierMode: "HEURISTIC" | "LLM_GATED";
  recordVersion: number;
  updatedAt: string;
};

export type SemanticMemoryStatus = {
  schemaVersion: string;
  semanticEnabled: boolean;
  autoSaveEnabled: boolean;
  availabilityReason: string;
  profile: string;
  productionGate: string;
  pgvectorAvailable: boolean;
  retrievalMode?: string;
  workerWiredInModelGateway?: boolean;
  externalBackgroundEmbeddingEnabled?: boolean;
  externalBackgroundEmbeddingPolicy?: string;
  provider: string;
  embeddingModelVersion: string;
  embeddingDimensions: number;
  previousModelVersions?: string[];
  reindexRequired?: boolean;
  consentGranted: boolean;
  cursor: {
    status: string;
    lastIndexedSourceEpoch: number;
    restoreIncarnation: number;
    rebuildRequestedAt: string | null;
    lastRebuiltAt: string | null;
    lastErrorCode: string | null;
  } | null;
  jobs: {
    pending: number;
    processing: number;
    succeeded: number;
    rejectedStale: number;
    failed: number;
    deadLetter: number;
  };
  indexedVectorCount: number;
  latestReceipt: {
    outcome: string;
    reasonCode: string | null;
    recordedAt: string;
  } | null;
};

export type GeneratedArtifactFormat = "docx" | "xlsx" | "pptx" | "pdf" | "png" | "svg" | "html";

export type GeneratedArtifactRef = {
  artifactId: string;
  versionGroupId: string;
  version: number;
  parentArtifactId: string | null;
  format: GeneratedArtifactFormat;
  mimeType: string;
  fileName: string;
  byteSize: number;
  sha256: string;
  renderer: string;
  rendererVersion: string;
  fontStatus: string;
  status: string;
  warnings: string[];
  formulasEvaluated: boolean;
  createdAt: string;
  expiresAt: string;
  retentionExpiresAt?: string | null;
  revokedAt: string | null;
  metadataEncrypted?: boolean;
  keyVersion?: string | null;
  downloadUrl: string;
  inspectUrl: string;
};

export type GeneratedArtifactCapabilities = {
  enabled: boolean;
  reason: string;
  formats: GeneratedArtifactFormat[];
  deckBackends: {
    active: string;
    deckcraftMcp: string;
    deckcraftConfigured?: boolean;
    fallbackActive?: boolean;
    visualQaPerformed?: boolean;
  };
  visualQaPerformed?: boolean;
  metadataEncryptionSupported?: boolean;
  encryptedAtRest: boolean;
  keyVersion?: string | null;
  isolation: string;
  roundTripEditSupported?: boolean;
  reviseModes?: string[];
  resourceGoverned?: boolean;
  formatCapabilities?: Record<
    string,
    {
      mimeType: string;
      planRegenerationSupported: boolean;
      roundTripEditSupported: boolean;
    }
  >;
};

export type GeneratedArtifactPreviewResponse = {
  artifact: GeneratedArtifactRef;
  inspection: {
    passed: boolean;
    format: GeneratedArtifactFormat;
    verifier: string;
    slideCount: number | null;
    sheetCount: number | null;
    paragraphCount: number | null;
    pageCount: number | null;
    formulaCells: Array<{ sheet: string; cell: string; formula: string }>;
    formulasEvaluated: boolean;
    visualQaPerformed?: boolean;
    fontStatus: string;
    warnings: string[];
    previewKind: string;
    previewAvailable: boolean;
    previewReason: string | null;
    visualPreviewAvailable: boolean;
    visualPreviewReason: string | null;
    structuredPreview?: Record<string, unknown> | null;
  };
  preview: {
    available: boolean;
    kind: string;
    reason: string | null;
    html?: string;
    downloadUrl?: string;
    structured?: Record<string, unknown>;
  };
};

export type CampaignItem = {
  id: string;
  state: string;
  controlVersion: number;
  goalRevision: string;
  updatedAt: string;
};

export type WatchItem = {
  watchId: string;
  timezoneId: string;
  localHour: number;
  localMinute: number;
  maxOccurrences: number;
  revision: number;
  active: boolean;
  lifecycleState?: "active" | "paused" | "retired";
  createdAt: string;
  nextRunUtc?: string | null;
  targetUrl?: string | null;
  sourceConfig?: Record<string, unknown>;
  extractionSpec?: Record<string, unknown>;
  changePolicy?: Record<string, unknown>;
  notificationBindingIds?: string[];
  profileCode?: string;
  autoDispatchEnabled?: boolean;
};

export type NotificationAttemptItem = {
  id: string;
  intentId: string;
  bindingId: string;
  attemptNo: number;
  claimedLeaseEpoch: number;
  disposition: string;
  providerReceiptRef: string | null;
  errorCode: string | null;
  permitIssuedAt: string | null;
  startedAt: string;
  finishedAt: string | null;
};

export type NotificationBinding = {
  id: string;
  channel: "webhook" | "telegram";
  label: string;
  destinationScheme: string;
  destinationHost: string;
  destinationPort: number;
  redactedTarget: string;
  bindingVersion: number;
  consentGranted: boolean;
  consentVersion: number;
  quietStartHour: number | null;
  quietEndHour: number | null;
  timezoneId: string;
  optedOutAt: string | null;
  revokedAt: string | null;
  createdAt: string;
  updatedAt: string;
};

export type NotificationIntentItem = {
  id: string;
  bindingId: string;
  bindingVersion: number;
  consentVersion: number;
  semanticEventKey: string;
  deliveryPurpose: string;
  sourceKind: string;
  sourceRef: string;
  evidenceUrls: string[];
  observedAt: string;
  priority: string;
  title: string;
  summaryText: string;
  status: string;
  attemptCount: number;
  lastErrorCode: string | null;
  providerReceiptRef: string | null;
  notBeforeAt: string;
  deliveredAt: string | null;
  readAt: string | null;
  createdAt: string;
};

export type DryRunRecipient = {
  bindingId: string;
  label: string;
  channel: "webhook" | "telegram";
  redactedTarget: string;
  eligible: boolean;
  blockedReason: string | null;
  wouldDeferUntil: string | null;
};

export type DryRunPreview = {
  dryRun: true;
  evaluatedAt: string;
  recipientCount: number;
  sendableCount: number;
  recipients: DryRunRecipient[];
};

export type ChangeFieldDiffItem = {
  fieldPath: string;
  kind: string;
  classification: string;
  before: Record<string, unknown> | null;
  after: Record<string, unknown> | null;
  deltaMinorUnits?: string | null;
  relativeBps?: number | null;
  evidenceRefs: string[];
};

export type ChangeDecisionItem = {
  schemaVersion: string;
  decisionId: string;
  watchId: string;
  watchDefinitionRevision: number;
  seriesDigest: string;
  observationId: string;
  previousSnapshotId: string | null;
  currentSnapshotId: string;
  outcome: string;
  shouldNotify: boolean;
  changedFields: ChangeFieldDiffItem[];
  noiseFields: string[];
  reasonCodes: string[];
  evidenceRefs: string[];
  baselineUpdated: boolean;
  newBaselineVersion: number | null;
  semanticEventKey: string | null;
  evaluatedAt: string;
  sourceAt: string | null;
  retrievedAt: string;
  observedAt: string | null;
  freshnessStatus: string;
  errorCode: string | null;
  deduplicated?: boolean;
};

export type ChangeBaselineItem = {
  watchId: string;
  seriesDigest: string;
  seriesKey: Record<string, string>;
  version: number;
  snapshotId: string;
  observationId: string;
  sourceAt: string | null;
  observedAt: string;
  retrievedAt: string;
  evidenceRef: string | null;
  fields: Record<string, Record<string, unknown>>;
  lastNotifiedAt: string | null;
  policy?: Record<string, unknown>;
};

export type WatchChangeDetail = {
  schemaVersion: string;
  autoWatchDispatchWired?: boolean;
  watchDispatchReason?: string;
  watchDispatchLastError?: string;
  mode?: string;
  watch: {
    watchId: string;
    active: boolean;
    lifecycleState?: string;
    revision: number;
    timezoneId: string;
    localHour: number;
    localMinute: number;
    nextRunUtc: string | null;
    targetUrl?: string | null;
    sourceConfig?: Record<string, unknown>;
    extractionSpec?: Record<string, unknown>;
    changePolicy?: Record<string, unknown>;
    notificationBindingIds?: string[];
    profileCode?: string;
    autoDispatchEnabled?: boolean;
  };
  series: ChangeBaselineItem[];
  latestDecision: ChangeDecisionItem | null;
  lastSuccessfulObservation: ChangeDecisionItem | null;
  lastFailedCheck: ChangeDecisionItem | null;
  history: ChangeDecisionItem[];
  notifications: NotificationIntentItem[];
};

export type WatchChangePreviewResponse = {
  preview: true;
  emittedNotifications: number;
  decision: ChangeDecisionItem;
  currentBaseline: ChangeBaselineItem | null;
};

export type EventSubscriptionItem = {
  subscriptionId: string;
  subscriptionRef: string;
  revision: number;
  generation: number;
  provider: "github" | "x" | "gmail" | "webhook";
  transport: "signed_webhook" | "connector_poll" | "connector_stream";
  providerStableIdentity: string;
  displayHint: string | null;
  eventTypes: string[];
  goalTemplate: string;
  profile: string;
  status: "disabled" | "enabled" | "paused" | "revoked";
  eligibilityState: string;
  secretVersion: number;
  lastDeliveryAt: string | null;
  lastDispatchAt: string | null;
  lastErrorCode: string | null;
  createdAt: string;
  updatedAt: string;
};

export type EventIngressReceiptItem = {
  receiptId: string;
  deliveryId: string;
  state: string;
  attempts: number;
  maxAttempts: number;
  lastErrorCode: string | null;
  receivedAt: string;
};

export type EventWorkerHealth = {
  workerId: string;
  processRole: string;
  status: "running" | "manual_only" | "stopped" | "degraded";
  startedAt: string | null;
  lastPollAt: string | null;
  lastHeartbeatAt: string | null;
  stoppedAt: string | null;
  lagSeconds: number;
  pendingCount: number;
  retryCount: number;
  deadLetterCount: number;
  duplicateCount: number;
  processedCount: number;
  errorCount: number;
  lastError: string | null;
};

export type EventQueueStats = {
  pendingCount: number;
  retryCount: number;
  deadLetterCount: number;
  duplicateCount: number;
  lagSeconds: number;
};

export type EventDispatchReceiptItem = {
  dispatchId: string;
  decision: string;
  reasonCode: string;
  taskId: string | null;
  runId: string | null;
  dispatchedAt: string;
};

export type CapabilityItem = {
  component: string;
  integrationState: string;
  memoryEgressPath: string;
  externalActionsEnabled: boolean;
  ownerConsentRequired: boolean;
  hostVerified: boolean;
  productionReady: boolean;
};

export type DevProjectItem = {
  id: string;
  workspaceId: string;
  name: string;
  repository: string;
  defaultBranch: string;
  framework: string;
  repositoryBindingId: string | null;
  githubApiBase: string | null;
  preferences: {
    designPolicy?: string;
    demoAcceptancePolicy?: string;
    styleCandidates?: number;
    expertAdvisorEnabled?: boolean;
    releasePolicy?: string;
  };
  status: string;
  revision: number;
  createdAt: string;
  updatedAt: string;
};

export type DevCycleItem = {
  id: string;
  projectId: string;
  workspaceId: string;
  taskId: string;
  runId: string;
  version: number;
  phase: string;
  roundNumber: number;
  changeRequestRef: string;
  repository: string;
  branch: string;
  baseSha: string;
  commitSha: string | null;
  tests: Array<Record<string, unknown>>;
  reviews: Array<Record<string, unknown>>;
  pushReceipt: string | null;
  prReceipt: string | null;
  createdAt: string;
  updatedAt: string;
};

export type NtlintDryRunFile = { path: string; language: string };
export type NtlintDryRunEstimate = {
  status: "ESTIMATED" | "NO_TESTS";
  tests: number;
  files: number;
  questions: number;
  estimatedInputTokens: number;
  displayedUsd: string;
  displayedUsdPerMillion: string;
};
export type NtlintDryRunResult = {
  status: "ESTIMATED" | "NO_TESTS";
  commitSha: string;
  paths: string[];
  executionId: string;
  receiptId: string;
  estimate: NtlintDryRunEstimate;
  createdAt?: string;
};
export type NtlintDryRunHistoryItem = {
  status: string;
  commitSha: string;
  paths: string[];
  executionId: string;
  receiptId: string;
  estimate: NtlintDryRunEstimate;
  createdAt?: string;
};
export type DevDesignCandidate = {
  candidateId: string;
  label: string;
  fixtureRef: string;
  summary: string;
  desktopThumbRef: string;
  mobileThumbRef: string;
  viewports: string[];
  themes: string[];
  tokens?: { theme?: string; accent?: string };
};

export type DevDesignDecisionItem = {
  id: string;
  projectId: string;
  cycleId: string;
  goalRevision: number;
  designRevision: number;
  designPolicy: string;
  demoAcceptancePolicy: string;
  candidates: DevDesignCandidate[];
  recommendedCandidateId: string | null;
  selectedCandidateId: string | null;
  demoDecision: string;
  demoRenderArtifactId?: string | null;
  demoArtifactRef?: string | null;
  demoArtifactSha256?: string | null;
  demoSnapshotDigest: string | null;
  feedback: string | null;
  decidedAt: string | null;
  createdAt: string;
  updatedAt: string;
};

export type DevDebugFindingItem = {
  id: string;
  projectId: string;
  cycleId: string;
  previewLeaseId: string | null;
  commitSha: string;
  sourceUrlRedacted: string;
  consoleErrors: string[];
  networkErrors: string[];
  layoutIssues: string[];
  reproTestId: string | null;
  reproBeforeFailDigest: string | null;
  reproAfterPassDigest: string | null;
  status: string;
  createdAt: string;
};

export type DevPrRecordItem = {
  id: string;
  projectId: string;
  cycleId: string;
  repository: string;
  branch: string;
  headSha: string;
  prNumber: number | null;
  prUrl: string | null;
  idempotencyKey: string;
  intentId: string | null;
  effectStatus: string;
  ciState: string;
  repairAttempts: number;
  maxRepairAttempts: number;
  lastErrorCode: string | null;
  createdAt: string;
  updatedAt: string;
};

export type DeviceCapabilitiesItem = {
  enabled: boolean;
  state?: string;
  reason: string;
  profile: string;
  realDriversDefaultOff: boolean;
  productionReady: boolean;
  realDriversFlagEnabled?: boolean;
  realDriversWired?: boolean;
  managementAvailable?: boolean;
  mode?: string;
};

export type DeviceItem = {
  deviceId: string;
  identityId: string;
  displayName: string;
  origin: string;
  deviceClaimEpoch: number;
  connectionGeneration: number;
  revocationGeneration: number;
  online: boolean;
  paused: boolean;
  emergencyStopped: boolean;
  revoked: boolean;
  lastSeenAt: string | null;
  updatedAt: string | null;
};

export type DeviceConsentItem = {
  capabilityKind: string;
  granted: boolean;
  targetScope: Record<string, unknown>;
  consentVersion: number;
  expiresAt: string | null;
  revokedAt: string | null;
  updatedAt: string | null;
};

export type DeviceDispatchItem = {
  dispatchId: string;
  toolIntentId: string;
  operation: string;
  status: string;
  windowIdentity: string | null;
  windowGeneration: string | null;
  receiptRef: string | null;
  expiresAt: string | null;
  createdAt: string | null;
  updatedAt: string | null;
};

export type DeviceDetailResponse = {
  device: DeviceItem;
  consents: DeviceConsentItem[];
  dispatches: DeviceDispatchItem[];
  unknownCount: number;
};

export type WebExtractionCapabilities = {
  enabled: boolean;
  reason: string;
  profile: string;
  isolation: string;
  parserName: string;
  parserVersion: string;
  maxInputBytes: number;
  maxClaims: number;
  developmentOnly?: boolean;
  retentionGcWired?: boolean;
  encryptionConfigured?: boolean;
  productionReady?: boolean;
  note: string;
};

export type WebExtractionArtifact = {
  artifactId: string;
  sourceDigest: string;
  baseUrl: string;
  statusCode: number;
  contentType: string;
  byteLength: number;
  fetchedAt: string;
  sourceKind: string;
  provenanceKind?: string;
  createdAt: string;
  expiresAt?: string | null;
  revokedAt?: string | null;
  encrypted?: boolean;
};

export type WebExtractionLocator = {
  kind: string;
  selector: string;
  byteSpan: [number, number] | null;
  charSpan: [number, number] | null;
  excerpt: string;
  sourceDigest: string;
};

export type WebExtractionField = {
  fieldKey: string;
  role: string;
  valueState: "observed" | "estimated" | "unknown";
  normalizedValue: string | number | boolean | null;
  currency: string | null;
  unit: string | null;
  condition: string | null;
  sourceLayer: string;
  rawExcerpt: string;
  locator: WebExtractionLocator | null;
  sourceDigest: string;
  verified: boolean;
  unknownReason: string | null;
};

export type WebExtractionEvidence = {
  artifactId: string | null;
  fieldKey: string;
  role: string;
  valueState: string;
  normalizedValue: string | number | boolean | null;
  currency: string | null;
  unit: string | null;
  condition: string | null;
  sourceLayer: string;
  rawExcerpt: string;
  sourceDigest: string;
  baseUrl: string;
  fetchedAt: string;
  provenanceKind: string;
  verifiedLocator: boolean;
  verifiedAcquisition: boolean;
  verified: boolean;
  verification: string;
  unknownReason: string | null;
  locator: WebExtractionLocator | null;
  untrustedData: true;
};

export type WebExtractionContradiction = {
  fieldKey: string;
  role: string;
  entries: WebExtractionField[];
  reason: string;
};

export type WebExtractionTable = {
  tableIndex: number;
  caption: string | null;
  headers: string[];
  rows: string[][];
  warnings: string[];
  truncated: boolean;
  hasColspanOrRowspan: boolean;
};

export type WebExtractionResult = {
  artifactId: string;
  untrustedData: true;
  provenanceKind?: string;
  parserName: string;
  parserVersion: string;
  sourceDigest: string;
  baseUrl: string;
  statusCode: number;
  encodingUsed: string;
  fetchedAt: string;
  extractedAt: string;
  status: string;
  title: string | null;
  mainText: string;
  promptInjectionSignals: string[];
  fields: WebExtractionField[];
  contradictions: WebExtractionContradiction[];
  tables: WebExtractionTable[];
  evidence?: WebExtractionEvidence[];
  warnings: string[];
  budget: {
    charBudget: number;
    charsUsed: number;
    tokenBudget: number;
    tokensEstimated: number;
    truncated: boolean;
    coverage: Record<string, unknown>;
  };
};

export type ConnectorOperationItem = {
  operationId: string;
  method: string;
  pathPattern: string;
  scope: string;
  riskClass: string;
  readOnly: boolean;
  enabledByDefault: boolean;
  credentialType: string;
  maxPages?: number;
  maxItems?: number;
  maxBytes?: number;
  deadlineS?: number;
};

export type ConnectorProviderItem = {
  providerId: string;
  displayName: string;
  version: string;
  adapterKind: string;
  origin: string;
  manifestDigest: string;
  stage: string;
  activationRevision: number;
  revocationEpoch: number;
  tosApproved: boolean;
  complianceBasis: string;
  complianceExpiresAt: string;
  eligibility: string;
  oauthSupported?: boolean;
  allowedScopes?: string[];
  allowedRedirectUris?: string[];
  operations: ConnectorOperationItem[];
  connection: {
    status: string;
    enabled: boolean;
    credentialType: string;
    credentialRef: string | null;
    grantedScopes: string[];
    lastErrorCode: string | null;
    lastHealthAt: string | null;
    lastObservedAt: string | null;
    version: number;
  };
};

export type ConnectorProvidersResponse = {
  enabled: boolean;
  reason?: string;
  vaultConfigured?: boolean;
  vaultDisabledReason?: string | null;
  oauthEnabled: boolean;
  oauthDisabledReason: string | null;
  providers: ConnectorProviderItem[];
};

export type ConnectorOAuthStartResult = {
  providerId: string;
  authorizationUrl: string;
  state: string;
  codeChallengeMethod: string;
  requestedScopes: string[];
  expiresAt: string;
};

export type ConnectorTestResult = {
  providerId: string;
  operationId: string;
  ok: boolean;
  status: string;
  errorCode: string | null;
  checkedAt: string;
};

export type IntelligenceStatus = {
  enabled: boolean;
  reason: string;
  profile: string;
  productionReady: boolean;
  autoPurchaseEnabled: boolean;
  autoNotifyEnabled: boolean;
  autoWatchEnabled: boolean;
};

export type IntelligenceComparison = {
  leftKey: string;
  rightKey: string;
  pairKey: string;
  entityKind: string;
  decision: "MATCH" | "REVIEW" | "UNRESOLVED" | "REJECT";
  scoreBps: number;
  isCalibrated: boolean;
  calibratedProbabilityBps: number | null;
  confidenceLabel: string;
  vetoCodes: string[];
  reasons: string[];
  features?: Record<string, unknown>;
};

export type IntelligenceEvidenceRef = {
  evidence_id: string;
  source_id: string;
  fetched_at: string;
  observed_at?: string | null;
  source_published_at?: string | null;
  valid_until?: string | null;
  artifact_id?: string | null;
  source_url_sanitized?: string | null;
  content_sha256?: string | null;
  locator?: Record<string, unknown> | null;
};

export type IntelligenceComponentBreakdown = {
  componentId: string;
  kind: string;
  direction: string;
  quality: string;
  convertedMinor: string | null;
  currency: string;
  evidenceId: string | null;
  note: string | null;
};

export type IntelligenceDecisionRisk = {
  scenarioId: string;
  entityId: string;
  status: string;
  quality: string;
  currency: string;
  totalCost?: {
    worstMinor: string | null;
    baseMinor: string | null;
    bestMinor: string | null;
  };
  grossRevenue?: {
    worstMinor: string | null;
    baseMinor: string | null;
    bestMinor: string | null;
  };
  netPnl: {
    worstMinor: string | null;
    baseMinor: string | null;
    bestMinor: string | null;
  };
  meetsMinProfitConfirmed: boolean;
  unknownFactors: string[];
  conditionFailures: string[];
  breakdown?: IntelligenceComponentBreakdown[];
  evidenceRefs?: IntelligenceEvidenceRef[];
  computedAt?: string;
};

export type IntelligenceTrend = {
  scopeKey: string;
  metric?: string;
  unit?: string;
  currency?: string | null;
  windowStart?: string;
  windowEnd?: string;
  status: string;
  direction: string;
  changeRatio?: number | null;
  coverageRatio: number;
  independentOriginClusters: number;
  independence: string;
  causalityClaim: string;
  evidenceIds?: string[];
  warnings?: string[];
};

export type IntelligenceAnalysisResult = {
  assessmentId: string;
  status: string;
  payload: {
    comparisons: IntelligenceComparison[];
    decisionRisks: IntelligenceDecisionRisk[];
    trendAssessments: IntelligenceTrend[];
    verifiedAcquisition?: boolean;
    unverifiedInput?: boolean;
  };
};

export type IntelligenceEntityMapping = {
  mapping_id: string;
  canonical_entity_id: string;
  entity_kind: string;
  revision: number;
  status: string;
  decision: string;
  member_record_keys: string[];
};

export type IntelligenceReliabilityProfile = {
  sourceKey: { provider_id: string; method: string; domain: string };
  sourceKeyDigest: string;
  attempts: number;
  availabilityRate: number | null;
  corroborationStatus: string;
  independentOriginClusters: number;
  admission: string;
  status: string;
};

export type IntelligenceRadarResult = {
  planId: string;
  status: string;
  outcome: {
    status: string;
    coverageRatio: number;
    verifiedOpportunities: Array<Record<string, unknown>>;
    needsReview: Array<Record<string, unknown>>;
    excludedCandidates: Array<Record<string, unknown>>;
    autoPurchaseExecuted: boolean;
    autoNotifyExecuted: boolean;
    autoWatchRegistered: boolean;
  };
};

export class ApiClientError extends Error {
  status: number;
  code: string;
  retryAfterSeconds: number | null;

  constructor(status: number, code: string, retryAfterSeconds: number | null = null) {
    super(`HTTP ${status}: ${code}`);
    this.status = status;
    this.code = code;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

export function extractErrorCode(rawText: string, status: number): string {
  try {
    const parsed = JSON.parse(rawText) as { error?: unknown; detail?: { error?: unknown } | unknown };
    if (typeof parsed.error === "string") return parsed.error;
    if (parsed.detail && typeof parsed.detail === "object" && "error" in parsed.detail) {
      return String((parsed.detail as { error: unknown }).error);
    }
    if (typeof parsed.detail === "string") return parsed.detail;
  } catch {
    // fallback below
  }
  return rawText.trim() || `HTTP_${status}`;
}

export type ApiStatusResponse<T> = {
  status: number;
  data: T;
  location: string | null;
};

export type MarketplaceStatusResponse = {
  enabled: boolean;
  reason: string;
  profile: string;
  productionReady: boolean;
};

export type MarketplaceWarning = {
  source: string;
  code: string;
  retryAfterSeconds?: number;
};

export type MarketplaceItem = {
  id: string;
  source: "mcp" | "clawhub";
  kind: "MCP" | "SKILL";
  name: string;
  summary: string;
  publisher: string;
  publisherId?: string | null;
  slug?: string | null;
  version?: string | null;
  url: string;
  identity: string;
  transport?: string | null;
  endpointUrl?: string | null;
  catalogStatus: string;
  installable: boolean;
  installed: boolean;
  connected: boolean;
  enabled: boolean;
  authState?: string;
  providerId?: string;
  installationId?: string;
  effectiveState?: string;
  provenance: Record<string, unknown>;
  notice: string;
};

export type MarketplaceListResponse = {
  items: MarketplaceItem[];
  nextCursor: string | null;
  warnings: MarketplaceWarning[];
  partial: boolean;
};

export type MarketplaceJob = {
  id: string;
  kind: string;
  status: "queued" | "running" | "succeeded" | "failed" | "cancelled";
  targetRef: string;
  progressPct: number;
  result: Record<string, unknown>;
  errorCode: string | null;
  errorDetail: string | null;
  createdAt: string;
  updatedAt: string;
};

export type SkillScanFinding = {
  ruleId: string;
  severity: string;
  path: string;
  line: number | null;
  rationale: string;
  recommendation: string;
};

export type SkillScanResult = {
  blocking: boolean;
  complete: boolean;
  truncated: boolean;
  digest: string;
  findings: SkillScanFinding[];
  limitations: string;
};

export type SkillFileEntry = {
  relativePath: string;
  sha256: string;
  byteSize: number;
  mediaType: string;
};

export type SkillManifestWire = {
  name: string;
  version: string;
  description: string;
  entry: string;
  source: {
    kind: string;
    originUri: string;
    publisherId: string | null;
    publisherHandle: string | null;
    commitSha: string | null;
    artifactDigest: string | null;
    catalogKey: string | null;
    subdir: string | null;
  };
  requestedCapabilities: string[];
  dependencies: Array<{ skillName: string; range: string; optional: boolean }>;
  files: SkillFileEntry[];
  provenance: Record<string, unknown>;
};

export type SkillReleaseWire = {
  id: string;
  state: string;
  trustLevel: string;
  contentDigest: string;
  manifest: SkillManifestWire;
  scan: SkillScanResult | null;
  createdAt: string;
};

export type SkillInstallationWire = {
  id: string;
  skillName: string;
  releaseId: string;
  desired: string;
  effective: string;
  recordVersion: number;
  activationGeneration: number;
  revocationEpoch: number;
  approvedReleaseDigest: string | null;
  policyRevision: string | null;
  createdAt: string;
  updatedAt: string;
  revokedAt: string | null;
};

export type SkillReceiptWire = {
  id: string;
  action: string;
  outcome: string;
  installationId: string | null;
  releaseId: string | null;
  result: Record<string, unknown>;
  createdAt: string;
};

export type McpPinnedToolItem = {
  toolId: string;
  alias: string;
  sourceName: string;
  descriptorRevision: string;
  riskClass: string;
  approvalRequired: boolean;
};

export type McpProviderItem = {
  id: string;
  providerId: string;
  displayName: string;
  sourceKind: "official_mcp_registry" | "manual" | "connector_linked";
  catalogIdentity: string | null;
  sourceUrl: string | null;
  endpointUrl: string;
  endpointFingerprint: string;
  transport: "streamable_http";
  pinnedVersion: string;
  manifestDigest: string;
  schemaDigest: string;
  manifest: Record<string, unknown>;
  allowedTools: string[];
  vettingStatus: string;
  approvalStatus: "pending" | "approved" | "rejected" | "revoked";
  approvedByUserId: string | null;
  approvedByRole: string | null;
  approvedAt: string | null;
  desiredState: "disabled" | "enabled";
  effectiveState: string;
  executionReadiness?: string;
  runtimeConfigured?: boolean;
  runtimeConfigReason?: string | null;
  runtimeVerified?: boolean;
  runtimeExecutable?: boolean;
  installed: boolean;
  enabled: boolean;
  connected: boolean;
  authMode: "none" | "bearer" | "api_key_header" | "oauth2";
  authState: string;
  connectorProviderId: string | null;
  connectorSummary: Record<string, unknown> | null;
  connectorSetupTab: string;
  credentialBindingRef: string | null;
  recordVersion: number;
  revocationEpoch: number;
  generation: number;
  revokedAt: string | null;
  createdAt: string;
  updatedAt: string;
  pinnedTools: McpPinnedToolItem[];
};

export type McpDiscoveredTool = {
  name: string;
  description: string;
  descriptorRevision: string;
  inputSchema: Record<string, unknown>;
  outputSchema?: Record<string, unknown>;
  riskClass: string;
  approvalRequired: boolean;
};

export type McpDiscoverResponse = {
  untrustedData: true;
  providerId: string;
  endpointUrl: string;
  protocolRevision: string;
  serverName: string;
  serverVersion: string;
  pages: number;
  bytes: number;
  toolCount: number;
  tools: McpDiscoveredTool[];
  schemaDigest: string;
  matchesPinnedSchema?: boolean;
  provider?: McpProviderItem;
};

export type ApiClient = ReturnType<typeof createClientRequest>;

export function createClientRequestWithStatus(
  getCsrf: () => string | null,
  onUnauthorized: () => void,
) {
  return async function apiFetchWithStatus<T>(
    path: string,
    init: RequestInit = {},
  ): Promise<ApiStatusResponse<T>> {
    const method = (init.method ?? "GET").toUpperCase();
    const headers = new Headers(init.headers ?? {});
    if (init.body && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
    const csrf = getCsrf();
    if (csrf && ["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
      headers.set("X-CSRF-Token", csrf);
    }
    const res = await fetch(path, {
      ...init,
      headers,
      credentials: "include",
    });
    const text = await res.text();
    if (!res.ok) {
      if (res.status === 401) {
        onUnauthorized();
      }
      const retryHdr = res.headers.get("Retry-After");
      const retryParsed = retryHdr && /^\d+$/.test(retryHdr.trim()) ? Number(retryHdr.trim()) : null;
      throw new ApiClientError(res.status, extractErrorCode(text, res.status), retryParsed);
    }
    return {
      status: res.status,
      data: (text ? JSON.parse(text) : {}) as T,
      location: res.headers.get("Location"),
    };
  };
}

export function createClientRequest(
  getCsrf: () => string | null,
  onUnauthorized: () => void,
) {
  const withStatus = createClientRequestWithStatus(getCsrf, onUnauthorized);
  return async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
    const res = await withStatus<T>(path, init);
    return res.data;
  };
}

export function makeIdempotencyKey(prefix: string): string {
  const rand =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID()
      : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `${prefix}-${rand}`.slice(0, 120);
}

const trackedObjectUrls = new Set<string>();

export function registerObjectUrl(url: string): string {
  trackedObjectUrls.add(url);
  return url;
}

export function revokeObjectUrl(url: string): void {
  if (trackedObjectUrls.has(url)) {
    trackedObjectUrls.delete(url);
    URL.revokeObjectURL(url);
  }
}

export function revokeAllObjectUrls(): void {
  for (const url of trackedObjectUrls) {
    URL.revokeObjectURL(url);
  }
  trackedObjectUrls.clear();
}

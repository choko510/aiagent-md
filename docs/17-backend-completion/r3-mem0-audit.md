# R3 Mem0 Full Capability Audit, Graph Evaluation & Benchmark (`mem0ai==2.2.1`)

## 1. Pinned Version Decision
- **Pinned Version:** `mem0ai==2.2.1` (Python 3.13 compatible, verified in `backend/uv.lock`, zero lockfile churn).
- **Decision:** Retain `mem0ai==2.2.1` rather than blindly upgrading; all extraction/update/procedural prompts and reranker interfaces needed by `ManagedMem0Extractor` and `HybridMemoryRetriever` are present in `2.2.1`.

## 2. 20-Feature Capability Audit (`mem0ai==2.2.1` OSS Source Verified)

| # | Feature | In `2.2.1` OSS | Hosted-only | Used in aiagent-md (R3) | Governance / Restriction |
|---|---|---|---|---|---|
| 1 | Memory Extraction | Yes (`USER_MEMORY_EXTRACTION_PROMPT`) | No | **Yes** (`ManagedMem0Extractor`) | Routed via `ModelGateway` + budget cap + secret/injection filter |
| 2 | Fact Extraction | Yes (`FACT_RETRIEVAL_PROMPT`) | No | **Yes** (`ManagedMem0Extractor`) | Typed `MemoryKind`, untrusted web blocked |
| 3 | Automatic Memory Add | Yes (`Memory.add`) | No | **Managed** (`CONSENTED_AUTOSAVE`) | Direct SDK DB write blocked; delegated to `PostgresFeedbackLearningStore` |
| 4 | Update Candidate Generation | Yes (`DEFAULT_UPDATE_MEMORY_PROMPT`) | No | **Yes** (`ProposedMemoryOp.UPDATE`) | Explicit user preferences require approval to override |
| 5 | Delete Candidate Generation | Yes (`Memory.delete`) | No | **Yes** (`ProposedMemoryOp.DELETE`) | Destructive deletes require explicit human approval |
| 6 | Conflict Resolution | Yes | No | **Yes** (`ManagedMem0Extractor` + `HybridMemoryRetriever`) | Conflict-aware dedup; never silently mutates Evidence/Authority |
| 7 | Deduplication | Yes | No | **Yes** (`NOOP` + content hash) | Zero duplicate rows on identical content |
| 8 | Semantic Search | Yes (`Memory.search`) | No | **Yes** (`Mem0SemanticAdapter` + `HybridMemoryRetriever`) | Canonical DB re-authorization mandatory; plaintext-free vectors |
| 9 | Hybrid Search | Partial | No | **Yes** (`HybridMemoryRetriever`) | Semantic + keyword + entity + recency + explicit preference boost |
| 10 | Reranking | Yes (`mem0.reranker.*`) | No | **Yes** (`HybridMemoryRetriever` deterministic ranker) | External paid reranker APIs opt-in only via Sentinel |
| 11 | Entity-aware Retrieval | Partial (`entity_store`) | No | **Yes** (`HybridMemoryRetriever.query_entities`) | PostgreSQL-backed entity tag matching; no external Graph DB |
| 12 | Graph Memory | **No** (`_add_to_graph=False` in `2.2.1` core) | Requires Neo4j/Kuzu extras | **Not Adopted** | See §3 rationale below |
| 13 | Metadata Filtering | Yes | No | **Yes** (tenant/owner/workspace/scope SQL predicates) | Enforced by PostgreSQL RLS + `owner_user_id` + `workspace_id` |
| 14 | Memory History | Yes (`SQLiteManager`) | No | **Replaced by PG** | Local SQLite blocked; canonical history in PostgreSQL version PK |
| 15 | Batch Operations | Yes | No | **Yes** (`POST /v1/memory/managed/extract` batch `facts`) | Bounded (`max_length=20`) |
| 16 | Async Operations | Yes (`AsyncMemory`) | No | **Yes** (async FastAPI routes + thread-offloaded PG) | Non-blocking API |
| 17 | Local Embedding Provider | Yes (`mem0.configs.embeddings`) | No | **Supported via ModelGateway** | Direct provider egress blocked; Sentinel-enforced |
| 18 | LLM Provider Abstraction | Yes (`mem0.configs.llms`) | No | **Replaced by ModelGateway** | Direct SDK LLM calls blocked to preserve budget & consent |
| 19 | Custom Extraction Prompts | Yes (`mem0.configs.prompts`) | No | **Yes** (`load_pinned_mem0_prompts`) | Lazy-loaded only when enabled (`M0-T24`) |
| 20 | Automatic Memory Management | Yes | No | **Managed Policy Modes** | 5 modes: `OFF`, `RETRIEVAL_ONLY`, `EXTRACT_CANDIDATES`, `APPROVAL_REQUIRED`, `CONSENTED_AUTOSAVE` |

## 3. Graph Memory Evaluation (MEM-R3-F)
- Inspected `mem0ai==2.2.1` `mem0.memory.main.Memory`: `_add_to_graph` is `False` (no built-in graph engine without adding external Neo4j/Kuzu/Graphiti services).
- Adding an external Graph DB introduces cross-store tenant isolation, deletion/tombstone consistency, and backup/restore incarnation risks without proven Recall gain over PostgreSQL + Entity-aware Hybrid Retrieval (`Recall@3 = 1.0`, `stale_revoked_misuse_rate = 0.0`).
- **Decision:** Adopt Entity-aware Hybrid Retrieval backed by PostgreSQL; do **not** add an external Graph DB dependency.

## 4. Measured Memory Benchmark (`r3-memory-benchmark.json`)
| Mode | Recall@3 | Precision@3 | NDCG@3 | Stale/Revoked Misuse | Latency (5 queries) |
|---|---|---|---|---|---|
| A: No Memory | `0.0000` | `0.0000` | `0.0000` | `0.0000` | `0.015 ms` |
| B: Keyword Only | `0.2000` | `0.2000` | `0.2000` | `0.0000` | `0.369 ms` |
| C: Semantic Only (re-authorized) | `1.0000` | `0.3333` | `0.9262` | `0.0000` | `0.300 ms` |
| D: Managed Mem0 Hybrid | `1.0000` | `0.3333` | `0.9262` | `0.0000` | `0.327 ms` |

## 5. Conditional Production Activation (R3-5)
- `semantic_memory_availability_decision` remains **default-OFF** (`AIAGENT_MEMORY_SEMANTIC_ENABLED=0`) and **fail-closed in `production`**.
- Production activation succeeds (`OK_CONDITIONAL_PRODUCTION`) **only** when explicit `operator_opt_in=True` AND all 16 safety preconditions in `ProductionMem0ActivationContext` are verified (`M0-T20`, `M0-T21`).

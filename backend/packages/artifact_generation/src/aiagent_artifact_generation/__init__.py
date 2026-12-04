"""AI-02 Artifact Generation package."""

from .contracts import (
    MIME_TYPES,
    ArtifactFormat,
    ArtifactGenError,
    ArtifactManifestV1,
    GenerationLimits,
    GenerationRequestV1,
    InspectionReportV1,
    RevisionRequestV1,
    artgen_availability_decision,
    sanitize_filename,
    sanitize_spreadsheet_text,
    validate_plan,
)
from .inspector import inspect_artifact
from .renderers import DeckCraftSlotRenderer, DeckRenderer, PythonPptxDeckRenderer, deck_backend_status
from .service import ArtifactGenerationService, artifact_ref_dict
from .storage_port import BackupInventoryReport, ScopedArtifactReadPort, ScopedArtifactRef, VerifiedLocator
from .store import (
    AdmittedImageResolver,
    ArtifactGenBlobStore,
    ArtifactGenStore,
    CompositeAdmittedImageResolver,
    GeneratedArtifactRecord,
    GenerationJobRecord,
    InMemoryAdmittedImageResolver,
    InMemoryArtifactGenStore,
    PostgresArtifactGenStore,
    Principal,
    load_artgen_key_ring_from_env,
)
from .worker import ArtifactWorker, SubprocessArtifactWorker, WorkerResult

__all__ = [
    "MIME_TYPES",
    "AdmittedImageResolver",
    "ArtifactFormat",
    "ArtifactGenBlobStore",
    "ArtifactGenError",
    "ArtifactGenStore",
    "ArtifactGenerationService",
    "ArtifactManifestV1",
    "ArtifactWorker",
    "BackupInventoryReport",
    "CompositeAdmittedImageResolver",
    "DeckCraftSlotRenderer",
    "DeckRenderer",
    "GeneratedArtifactRecord",
    "GenerationJobRecord",
    "GenerationLimits",
    "GenerationRequestV1",
    "InMemoryAdmittedImageResolver",
    "InMemoryArtifactGenStore",
    "InspectionReportV1",
    "PostgresArtifactGenStore",
    "Principal",
    "PythonPptxDeckRenderer",
    "RevisionRequestV1",
    "ScopedArtifactReadPort",
    "ScopedArtifactRef",
    "SubprocessArtifactWorker",
    "VerifiedLocator",
    "WorkerResult",
    "artgen_availability_decision",
    "artifact_ref_dict",
    "deck_backend_status",
    "inspect_artifact",
    "load_artgen_key_ring_from_env",
    "sanitize_filename",
    "sanitize_spreadsheet_text",
    "validate_plan",
]

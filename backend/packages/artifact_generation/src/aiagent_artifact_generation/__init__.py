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
from .renderers import DeckCraftSlotRenderer, DeckRenderer, PythonPptxDeckRenderer
from .service import ArtifactGenerationService, artifact_ref_dict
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
    "SubprocessArtifactWorker",
    "WorkerResult",
    "artgen_availability_decision",
    "artifact_ref_dict",
    "inspect_artifact",
    "load_artgen_key_ring_from_env",
    "sanitize_filename",
    "sanitize_spreadsheet_text",
    "validate_plan",
]

"""STEP 4 browser: fixture-only, fail-closed, no agent-facing Playwright handles."""

from .contracts import (
    ActionOutcome,
    Authority,
    BrowserError,
    BrowserTarget,
    CapturedFrame,
    FixtureResponse,
    FormInput,
    FrameProducerConfig,
    LiveObserveWorkerPort,
    Observation,
    ObserveState,
    ObserveTransportMode,
    PrivacyInspection,
    PrivacyState,
    RawCaptureResult,
    SessionView,
    State,
    TabSummary,
)
from .live_observe import LiveObservationManager, ObserveEvent, PrivacyGate, ViewerSubscription, safe_origin_of
from .service import BrowserSessionService
from .worker import PlaywrightBrowserWorker

__all__ = [
    "ActionOutcome",
    "Authority",
    "BrowserError",
    "BrowserSessionService",
    "BrowserTarget",
    "CapturedFrame",
    "FixtureResponse",
    "FormInput",
    "FrameProducerConfig",
    "LiveObservationManager",
    "LiveObserveWorkerPort",
    "Observation",
    "ObserveEvent",
    "ObserveState",
    "ObserveTransportMode",
    "PlaywrightBrowserWorker",
    "PrivacyGate",
    "PrivacyInspection",
    "PrivacyState",
    "RawCaptureResult",
    "SessionView",
    "State",
    "TabSummary",
    "ViewerSubscription",
    "safe_origin_of",
]

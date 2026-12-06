"""BE Wave 9 Component Regression Suite (Reclassified as COMPONENT in R1-G; real PRODUCT_E2E lives in test_r1_product_e2e_pg.py).

Note: Temporary file digest checks in test_e2e_07_08 test SHA-256 verification logic only, NOT real DeckCraft binary execution.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest
from aiagent_artifact_generation.versioning_and_deckcraft import (
    ArtifactVersionStore,
    RendererBackend,
    inspect_and_repair_artifact,
    verify_deckcraft_binary,
)
from aiagent_automation.persistent_goal import (
    DeterministicHeartbeatLoop,
    HeartbeatAction,
    PersistentGoal,
)
from aiagent_browser.learned_actions import (
    DomFingerprint,
    LearnedBrowserActionEngine,
    RecordedBrowserStep,
    ReplayStatus,
    RunSessionFence,
)
from aiagent_browser.takeover_controller import BrowserSessionControl, TakeoverError
from aiagent_core.recovery_observability import (
    CostLatencyRecord,
    ObservabilityCostTracer,
    RestoreIncarnationFence,
)
from aiagent_core.resource_governor import (
    AdmissionAction,
    HostResourceGovernor,
    HostTelemetry,
    ResourceLimits,
)
from aiagent_development.advanced_factory import (
    CrossRepoCoordinator,
    ParallelPatchTournament,
    PatchCandidate,
    RepoChangePlan,
)
from aiagent_event_ingestion.notification_intelligence import (
    DeliveryAction,
    NotificationCandidate,
    NotificationIntelligenceEngine,
    NotificationIntent,
)
from aiagent_gateways.device_routing import (
    CrossDeviceHandoffManager,
    DeviceCapabilityAd,
    ExecutionRequirement,
    LocalCloudRouter,
    RouteTarget,
    TaskHandoffRecord,
)
from aiagent_intelligence.autonomous_radar import AutonomousDiscoveryPlanner, DiscoverySource
from aiagent_memory.feedback_learning import (
    FeedbackIntent,
    FeedbackLearningStore,
    FeedbackProvenance,
    FeedbackScope,
)
from aiagent_runtime.outcome_check import (
    CriterionClaim,
    EvidenceRecord,
    ResultVerifier,
    VerificationCriterion,
    VerificationVerdict,
)
from aiagent_runtime.pipelines import PipelineCheckpoint, PipelineStep, SandboxToolPipeline
from aiagent_runtime.planner import ExecutionPlan, GoalSpec, PlanStep, RunControlStatus
from aiagent_skills.self_improvement import CandidateStatus, SelfImprovingSkillEngine, TaskExperience
from aiagent_web_extraction.search_and_adapters import (
    SearchProviderSpec,
    SearchResultItem,
    SearchRouter,
)


@pytest.mark.asyncio
async def test_e2e_01_general_web_research() -> None:
    router = SearchRouter([SearchProviderSpec("search-a", priority=1)])

    async def _call(pid: str, q: str) -> list[SearchResultItem]:
        return [SearchResultItem("Spec", "https://docs.example/spec", "Verified facts", pid, 1)]

    _, items, _ = await router.search(query="agent spec", call_provider=_call)
    goal = GoalSpec(goal_id="e2e-01", objective="Research spec and cite")
    plan = ExecutionPlan(goal=goal, steps={"search": PlanStep("search", "web search", tool_name="search")})
    plan.mark_running("search")
    plan.mark_completed("search", summary=items[0].snippet, evidence_ids=["ev-web-1"])
    rep = ResultVerifier().verify(
        criteria=[VerificationCriterion("c1", "grounded citation")],
        claims=[CriterionClaim("c1", satisfied=True, evidence_ids=("ev-web-1",))],
        evidence_store={"ev-web-1": EvidenceRecord("ev-web-1", digest="sha256:web1", verified=True)},
    )
    assert plan.completion_outcome() == RunControlStatus.COMPLETED
    assert rep.verdict == VerificationVerdict.VERIFIED


def test_e2e_02_experience_learning_and_undo() -> None:
    store = FeedbackLearningStore()
    prov = FeedbackProvenance("t1", "u1", source_task_id="task-1")
    e1 = store.record(
        key="format",
        intent=FeedbackIntent.PREFERENCE,
        scope=FeedbackScope.USER,
        scope_id="u1",
        value="bullet",
        provenance=prov,
    )
    res1 = store.resolve_deterministic(tenant_id="t1", scopes={FeedbackScope.USER: "u1"}, consumer_task_id="task-2")
    assert res1["format"].value == "bullet"
    assert (
        store.undo(tenant_id="t1", scope=FeedbackScope.USER, scope_id="u1", key="format", expected_version=e1.version)
        is None
    )
    res2 = store.resolve_deterministic(tenant_id="t1", scopes={FeedbackScope.USER: "u1"}, consumer_task_id="task-3")
    assert "format" not in res2


@pytest.mark.asyncio
async def test_e2e_03_browser_replay_and_dom_drift_fallback() -> None:
    eng = LearnedBrowserActionEngine()
    fp = DomFingerprint("https://example.org", "/items", "dom1", "aria1")
    rec = eng.record_recipe(
        tenant_id="t1",
        owner_id="u1",
        purpose="read items",
        fingerprint=fp,
        steps=[RecordedBrowserStep("s1", "extract", ".item", "browser.read")],
    )
    fence = RunSessionFence("r1", "bs1", "t1", "u1", active=True)

    async def _allow(_f: RunSessionFence, _s: RecordedBrowserStep) -> bool:
        return True

    async def _run(_f: RunSessionFence, _s: RecordedBrowserStep) -> dict[str, Any]:
        return {"ok": True}

    ok = await eng.replay(
        recipe_id=rec.recipe_id, fence=fence, live_fingerprint=fp, authorize_step=_allow, execute_step=_run
    )
    assert ok.status == ReplayStatus.REPLAYED
    drift = await eng.replay(
        recipe_id=rec.recipe_id,
        fence=fence,
        live_fingerprint=DomFingerprint("https://example.org", "/items", "dom2", "aria1"),
        authorize_step=_allow,
        execute_step=_run,
    )
    assert drift.status == ReplayStatus.FALLBACK_DOM_DRIFT


def test_e2e_04_skill_improvement_lifecycle() -> None:
    eng = SelfImprovingSkillEngine()
    exp = TaskExperience(
        "t-1", "t1", "Parse invoice", ("fetch", "parse"), frozenset({"read"}), frozenset({"read"}), True
    )
    cand = eng.extract_candidate(name="invoice-parse", exp=exp, instructions="Extract line totals accurately")
    ev = eng.evaluate_candidate(
        candidate_id=cand.candidate_id,
        learned_quality=0.96,
        baseline_quality=0.92,
        learned_llm_calls=1,
        baseline_llm_calls=3,
        learned_cost_micro_usd=100,
        baseline_cost_micro_usd=300,
    )
    assert ev.non_inferior is True
    rel = eng.approve_and_release(candidate_id=cand.candidate_id, approver_id="human-owner", approver_is_ai=False)
    assert rel.status == CandidateStatus.APPROVED_RELEASED


def test_e2e_05_06_persistent_agent_radar_and_notification() -> None:
    goal = PersistentGoal(goal_id="g-auto", tenant_id="t1", objective="Monitor deals", budget_micro_usd=1000)
    loop = DeterministicHeartbeatLoop()
    d1 = loop.evaluate_tick(goal=goal, worker_id="w1", now_epoch=10.0, state_fingerprint="s1", logical_event_key="ev-1")
    assert d1.action == HeartbeatAction.DISPATCH_TASK and d1.llm_calls == 0

    plan = AutonomousDiscoveryPlanner(max_sources=2).build_plan(
        goal_id=goal.goal_id,
        candidates=[DiscoverySource("src1", "https://deals.example", 0.9)],
    )
    assert len(plan.selected_sources) == 1

    notif = NotificationIntelligenceEngine().evaluate(
        NotificationCandidate(
            "n1", "t1", "tg:1", "k1", NotificationIntent.REQUIRED_ALERT, "Deal", "Found", 10.0, user_required=True
        ),
        now_epoch=10.0,
        local_hour=3,
    )
    assert notif.action == DeliveryAction.DELIVER_NOW


def test_e2e_07_08_artifact_generation_multimodal_citation_and_edit(tmp_path: Path) -> None:
    b = tmp_path / "deckcraft"
    b.write_bytes(b"v1")
    ver = verify_deckcraft_binary(binary_path=b, expected_sha256=hashlib.sha256(b"v1").hexdigest())
    assert ver.backend == RendererBackend.DECKCRAFT_REAL
    store = ArtifactVersionStore()
    v1 = store.create(
        tenant_id="t1",
        artifact_id="rep-1",
        fmt="pptx",
        renderer_backend=ver.backend,
        pages=["Slide 1 [ev-mm-1]"],
        source_evidence_ids=["ev-mm-1"],
    )
    v2 = store.edit_page(
        tenant_id="t1",
        artifact_id="rep-1",
        page_index=0,
        new_content="Slide 1 Revised [ev-mm-1]",
        expected_version=v1.version,
    )
    _, qrep = inspect_and_repair_artifact(pages=list(v2.pages))
    assert qrep.passed is True and v2.version == 2


def test_e2e_09_10_autonomous_and_cross_repo_development() -> None:
    t = ParallelPatchTournament()
    res = t.run(
        base_sha="deadbeef",
        candidates=[
            PatchCandidate("p1", "deadbeef", "/wt/p1", True, True, 0.9, 0.9),
            PatchCandidate("p2", "deadbeef", "/wt/p2", True, True, 0.7, 0.8),
        ],
    )
    assert res.winner_id == "p1"
    cross = CrossRepoCoordinator(allowed_repos=frozenset({"core", "api"})).plan_integration(
        [
            RepoChangePlan("api", "1.1", depends_on_repos=("core",), approved=True),
            RepoChangePlan("core", "1.1", approved=True),
        ]
    )
    assert cross.ordered_repos == ("core", "api") and cross.ready_to_integrate is True


def test_e2e_11_local_device_collaboration_and_handoff() -> None:
    router = LocalCloudRouter()
    dev = DeviceCapabilityAd("pc1", "t1", "u1", "linux", permitted_capabilities=frozenset({"device.build"}))
    dec = router.route(req=ExecutionRequirement("t1", "u1", "device.build"), devices=[dev])
    assert dec.target == RouteTarget.LOCAL_DEVICE
    mgr = CrossDeviceHandoffManager()
    mgr.register(TaskHandoffRecord("t1", "t1", "u1", "pc1", "sha1", 1, "cp1"))
    rec2 = mgr.handoff(
        task_id="t1",
        tenant_id="t1",
        owner_id="u1",
        from_device_id="pc1",
        to_device_id="pc2",
        expected_revision=1,
        new_checkpoint_id="cp2",
        transfer_payload={"checkpoint": "cp2"},
    )
    assert rec2.active_device_id == "pc2"


@pytest.mark.asyncio
async def test_e2e_12_13_14_15_recovery_isolation_pressure_and_combined_loop() -> None:
    # E2E-12: Checkpoint recovery & incarnation fence
    cp = PipelineCheckpoint(pipeline_id="p-rec")
    fail_once = {"flag": True}

    async def _auth(_sid: str, _tool: str, _args: dict[str, Any]) -> bool:
        return True

    async def _exec(step: PipelineStep, _prev: dict[str, dict[str, Any]], _idem: str) -> dict[str, Any]:
        if step.step_id == "s2" and fail_once["flag"]:
            fail_once["flag"] = False
            raise RuntimeError("worker killed")
        return {"ok": True}

    pipe = SandboxToolPipeline(
        pipeline_id="p-rec",
        steps=[
            PipelineStep("s1", "sandbox_exec", {}, max_retries=0),
            PipelineStep("s2", "sandbox_exec", {}, depends_on=("s1",), max_retries=0),
        ],
        authorize=_auth,
        execute=_exec,
    )
    r1 = await pipe.run(checkpoint=cp)
    assert r1.succeeded is False
    r2 = await pipe.run(checkpoint=cp)
    assert r2.succeeded is True

    inc = RestoreIncarnationFence(incarnation=1)
    inc.bump_incarnation_on_restore()
    assert inc.admit_mutation(worker_incarnation=1, lease_id="L1", idempotency_key="k1")[0] is False

    # E2E-13: Isolation & Revocation
    ctrl = BrowserSessionControl("bs1", "t1", "u1", frozenset({"https://app.local"}))
    ctrl.revoke_and_disconnect("revoked")
    with pytest.raises(TakeoverError):
        ctrl.assert_agent_may_act()

    # E2E-14: Resource Pressure
    gov = HostResourceGovernor(ResourceLimits(max_ram_mb=2048, ram_high_watermark_pct=85.0, max_queue_depth=4))
    assert (
        gov.admit(HostTelemetry(used_ram_mb=1900, cpu_pct=50.0, queue_depth=1, open_fds=50)).action
        == AdmissionAction.REJECT_MEMORY_PRESSURE
    )

    # E2E-15: Combined Learning + Persistent Autonomy across multiple cycles
    fb = FeedbackLearningStore()
    fb.record(
        key="exclude_tag",
        intent=FeedbackIntent.EXCLUSION,
        scope=FeedbackScope.USER,
        scope_id="u1",
        value="sponsored",
        provenance=FeedbackProvenance("t1", "u1"),
    )
    loop = DeterministicHeartbeatLoop()
    goal = PersistentGoal("g-comb", "t1", "Continuous research", budget_micro_usd=1000)
    tracer = ObservabilityCostTracer()
    for cycle in range(1, 3):
        dec = loop.evaluate_tick(
            goal=goal,
            worker_id="w1",
            now_epoch=float(cycle * 100),
            state_fingerprint=f"fp-{cycle}",
            logical_event_key=f"ev-{cycle}",
        )
        assert dec.action == HeartbeatAction.DISPATCH_TASK
        prefs = fb.resolve_deterministic(
            tenant_id="t1", scopes={FeedbackScope.USER: "u1"}, consumer_task_id=dec.task_id or ""
        )
        assert prefs["exclude_tag"].value == "sponsored"
        loop.complete_task(goal, cost_micro_usd=150, progress_delta=0.5, next_eval_epoch=float((cycle + 1) * 100))
        tracer.record(
            CostLatencyRecord(
                dec.task_id or "",
                llm_calls=1,
                input_tokens=200,
                output_tokens=80,
                cached_tokens=150,
                cost_micro_usd=150,
                latency_ms=45.0,
            )
        )
    assert goal.completed_cycles == 2 and tracer.summary()["count"] == 2

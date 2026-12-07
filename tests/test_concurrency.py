import io
import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

gpd = pytest.importorskip("geopandas")
from shapely.geometry import Point  # noqa: E402
fastapi_testclient = pytest.importorskip("fastapi.testclient")


@pytest.fixture
def isolated_api(tmp_path, monkeypatch):
    raw_dir = tmp_path / "data" / "raw"
    outputs_dir = tmp_path / "data" / "outputs"
    raw_dir.mkdir(parents=True)
    outputs_dir.mkdir(parents=True)

    import apps.api.config as config
    import apps.api.storage as storage

    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "RAW_DIR", raw_dir)
    monkeypatch.setattr(config, "OUTPUTS_DIR", outputs_dir)
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "data" / "geo_agent.db")

    gdf = gpd.GeoDataFrame({"name": ["a"]}, geometry=[Point(0, 0)], crs="EPSG:4326")
    ds_dir = raw_dir / "demo"
    ds_dir.mkdir()
    gdf.to_file(ds_dir / "demo.gpkg", driver="GPKG")

    from apps.api.main import app

    with fastapi_testclient.TestClient(app) as client:
        yield client


def _wait_turn_status(client, conv_id, turn_id, target_statuses, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        detail = client.get(f"/api/conversations/{conv_id}").json()
        turn = next(t for t in detail["turns"] if t["id"] == turn_id)
        if turn["status"] in target_statuses:
            return turn
        time.sleep(0.02)
    raise AssertionError(f"Turn {turn_id} never reached {target_statuses}")


# -------------------------------------------------------------------------
# Test 1: Two independent workflows execute concurrently
# -------------------------------------------------------------------------
def test_1_two_independent_workflows_execute_concurrently(isolated_api, monkeypatch):
    import apps.api.conversations as conversations

    barrier = threading.Barrier(2, timeout=3.0)
    active_now = 0
    max_observed = 0
    lock = threading.Lock()

    class BarrierGraph:
        def stream(self, initial_state, stream_mode="updates"):
            nonlocal active_now, max_observed
            with lock:
                active_now += 1
                max_observed = max(max_observed, active_now)
            try:
                # Both workflows must reach this barrier simultaneously;
                # if serialized, barrier.wait() raises BrokenBarrierError.
                barrier.wait()
                yield {"finish": {"status": "completed"}}
            finally:
                with lock:
                    active_now -= 1

    monkeypatch.setattr(conversations, "get_graph", lambda: (BarrierGraph(), None))

    r1 = isolated_api.post(
        "/api/conversations", json={"task": "workflow A", "dataset": "demo"}
    ).json()
    r2 = isolated_api.post(
        "/api/conversations", json={"task": "workflow B", "dataset": "demo"}
    ).json()

    t1 = _wait_turn_status(isolated_api, r1["conversation_id"], r1["turn_id"], {"completed"})
    t2 = _wait_turn_status(isolated_api, r2["conversation_id"], r2["turn_id"], {"completed"})

    assert t1["status"] == "completed"
    assert t2["status"] == "completed"
    assert max_observed == 2


# -------------------------------------------------------------------------
# Test 2: Third workflow is queued while two are running
# -------------------------------------------------------------------------
def test_2_third_workflow_queued_and_dispatched_on_completion(isolated_api, monkeypatch):
    import apps.api.conversations as conversations

    release_a = threading.Event()
    release_bc = threading.Event()
    started_order: list[str] = []
    active_count = 0
    max_active = 0
    lock = threading.Lock()

    class ControlledGraph:
        def stream(self, initial_state, stream_mode="updates"):
            nonlocal active_count, max_active
            task = initial_state["task"]
            with lock:
                active_count += 1
                max_active = max(max_active, active_count)
                started_order.append(task)
            try:
                if task == "Task A":
                    release_a.wait(timeout=4.0)
                else:
                    release_bc.wait(timeout=4.0)
                yield {"finish": {"status": "completed"}}
            finally:
                with lock:
                    active_count -= 1

    monkeypatch.setattr(conversations, "get_graph", lambda: (ControlledGraph(), None))

    ca = isolated_api.post("/api/conversations", json={"task": "Task A", "dataset": "demo"}).json()
    cb = isolated_api.post("/api/conversations", json={"task": "Task B", "dataset": "demo"}).json()

    _wait_turn_status(isolated_api, ca["conversation_id"], ca["turn_id"], {"running"})
    _wait_turn_status(isolated_api, cb["conversation_id"], cb["turn_id"], {"running"})

    cc = isolated_api.post("/api/conversations", json={"task": "Task C", "dataset": "demo"}).json()
    time.sleep(0.08)

    turn_c = isolated_api.get(f"/api/conversations/{cc['conversation_id']}").json()["turns"][0]
    assert turn_c["status"] == "queued"
    assert max_active == 2

    # Complete A -> C must now transition from queued to running
    release_a.set()
    _wait_turn_status(isolated_api, ca["conversation_id"], ca["turn_id"], {"completed"})
    _wait_turn_status(isolated_api, cc["conversation_id"], cc["turn_id"], {"running"})

    assert max_active <= 2

    release_bc.set()
    _wait_turn_status(isolated_api, cb["conversation_id"], cb["turn_id"], {"completed"})
    _wait_turn_status(isolated_api, cc["conversation_id"], cc["turn_id"], {"completed"})
    assert max_active <= 2


# -------------------------------------------------------------------------
# Test 3: Per-conversation serialization & follow-up context seeding
# -------------------------------------------------------------------------
def test_3_per_conversation_serialization_and_context_seeding(isolated_api, monkeypatch):
    import apps.api.conversations as conversations

    turn0_started = threading.Event()
    release_turn0 = threading.Event()
    execution_log: list[tuple[str, str]] = []
    lock = threading.Lock()

    class SequentialTurnGraph:
        def stream(self, initial_state, stream_mode="updates"):
            tid = initial_state["turn_id"]
            with lock:
                execution_log.append(("start", tid))

            if "turn 0" in initial_state["task"]:
                turn0_started.set()
                release_turn0.wait(timeout=4.0)
                yield {
                    "search_docs": {
                        "retrieved_docs": [{"chunk_id": "doc-from-turn-0", "title": "buffer"}]
                    }
                }
                yield {"finish": {"status": "completed"}}
            else:
                # Verify Turn 1 received Turn 0's retrieved_docs via late seeding
                doc_ids = [d["chunk_id"] for d in initial_state.get("retrieved_docs", [])]
                assert "doc-from-turn-0" in doc_ids
                yield {"finish": {"status": "completed"}}

            with lock:
                execution_log.append(("end", tid))

    monkeypatch.setattr(conversations, "get_graph", lambda: (SequentialTurnGraph(), None))

    created = isolated_api.post(
        "/api/conversations", json={"task": "turn 0", "dataset": "demo"}
    ).json()
    conv_id = created["conversation_id"]
    t0_id = created["turn_id"]

    assert turn0_started.wait(timeout=3.0)

    # Submit Turn 1 while Turn 0 is still running
    t1_id = isolated_api.post(
        f"/api/conversations/{conv_id}/turns", json={"task": "turn 1"}
    ).json()["turn_id"]

    time.sleep(0.08)
    detail = isolated_api.get(f"/api/conversations/{conv_id}").json()
    turns_by_id = {t["id"]: t for t in detail["turns"]}
    assert turns_by_id[t0_id]["status"] == "running"
    assert turns_by_id[t1_id]["status"] == "queued"
    assert turns_by_id[t1_id]["turn_index"] == 1

    release_turn0.set()
    _wait_turn_status(isolated_api, conv_id, t0_id, {"completed"})
    _wait_turn_status(isolated_api, conv_id, t1_id, {"completed"})

    assert execution_log == [
        ("start", t0_id),
        ("end", t0_id),
        ("start", t1_id),
        ("end", t1_id),
    ]


# -------------------------------------------------------------------------
# Helper: FakeWarmContainer backed by real worker.py logic in-process
# -------------------------------------------------------------------------
class SimulatedWarmContainer:
    """
    Simulates a Docker container running a single persistent Python worker
    process with per-session namespaces and serialized exec_lock.
    """

    def __init__(self, slot: int, crash_on_token: str | None = None):
        self.slot = slot
        self.container_name = f"sim-pool-{slot}"
        self.exec_lock = threading.Lock()
        self.namespaces: dict[str, dict] = {}
        self.crash_on_token = crash_on_token
        self.restarts = 0

    def start(self):
        self.namespaces.clear()

    def stop(self):
        self.namespaces.clear()

    def send_command(self, payload: dict, on_acquired=None) -> dict:
        with self.exec_lock:
            if on_acquired is not None:
                on_acquired()

            action = payload.get("action", "execute")
            cid = payload.get("conversation_id", "default")

            if action == "cleanup":
                self.namespaces.pop(cid, None)
                return {"status": "cleaned", "conversation_id": cid}

            code = payload["code"]
            if self.crash_on_token and self.crash_on_token in code:
                self.restarts += 1
                self.namespaces.clear()
                return {
                    "status": "error",
                    "stdout": "",
                    "stderr": "",
                    "error_type": "SandboxWorkerCrash",
                    "error_message": "Simulated worker OOM crash",
                }

            ns = self.namespaces.setdefault(cid, {"__name__": "__main__"})
            buf = io.StringIO()

            # Capture print() per execution without mutating global sys.stdout
            # across concurrent threads in the same test process.
            def _captured_print(*args, **kwargs):
                kwargs.setdefault("file", buf)
                print(*args, **kwargs)

            ns["print"] = _captured_print

            try:
                exec(code, ns)
                return {"status": "success", "stdout": buf.getvalue(), "stderr": ""}
            except Exception as e:
                return {
                    "status": "error",
                    "stdout": buf.getvalue(),
                    "stderr": "",
                    "error_type": type(e).__name__,
                    "error_message": str(e),
                }
            except Exception as exc:
                return {
                    "status": "error",
                    "stdout": buf.getvalue(),
                    "stderr": "",
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                }

@pytest.fixture
def sim_pool(tmp_path, monkeypatch):
    import apps.executor_service.pool_manager as pm

    monkeypatch.setattr(pm, "INPUT_DIR", tmp_path / "raw")
    monkeypatch.setattr(pm, "PROJECTS_HOST_DIR", tmp_path / "projects")
    monkeypatch.setattr(pm, "S3_BUCKET", "")

    manager = pm.SandboxPoolManager(pool_size=2)
    manager.containers = [SimulatedWarmContainer(0), SimulatedWarmContainer(1)]
    return manager


# -------------------------------------------------------------------------
# Test 4: Two new sessions receive different sandbox allocations
# -------------------------------------------------------------------------
def test_4_two_new_sessions_receive_different_containers(sim_pool):
    slot_a = sim_pool.allocate_session("conv-A")
    slot_b = sim_pool.allocate_session("conv-B")

    assert slot_a == 0
    assert slot_b == 1
    # Re-querying preserves sticky affinity
    assert sim_pool.get_session_container("conv-A") == 0
    assert sim_pool.get_session_container("conv-B") == 1


# -------------------------------------------------------------------------
# Test 5: Two containers execute Python simultaneously (overlapping intervals)
# -------------------------------------------------------------------------
def test_5_two_containers_execute_simultaneously(sim_pool):
    intervals: dict[str, tuple[float, float]] = {}
    lock = threading.Lock()

    def run_job(cid: str):
        code = (
            "import time\n"
            "t0 = time.monotonic()\n"
            "time.sleep(0.25)\n"
            "t1 = time.monotonic()\n"
            "print(f'{t0},{t1}')\n"
        )
        res = sim_pool.execute_for_session(cid, code)
        assert res["status"] == "success"
        t0, t1 = map(float, res["stdout"].strip().split(","))
        with lock:
            intervals[cid] = (t0, t1)

    t_a = threading.Thread(target=run_job, args=("conv-A",))
    t_b = threading.Thread(target=run_job, args=("conv-B",))
    t_a.start()
    t_b.start()
    t_a.join(timeout=5.0)
    t_b.join(timeout=5.0)

    a0, a1 = intervals["conv-A"]
    b0, b1 = intervals["conv-B"]
    # Intervals must overlap in wall-clock time
    assert max(a0, b0) < min(a1, b1)


# -------------------------------------------------------------------------
# Test 6, 7 & 8: State persistence across chunks/turns & conversation isolation
# -------------------------------------------------------------------------
def test_6_7_8_persistence_isolation_and_multiturn_affinity(sim_pool):
    # Test 6: Chunk 1 -> Chunk 2 persistence in Conversation A
    r1 = sim_pool.execute_for_session("conv-A", "x = 100", turn_id="turn-0")
    r2 = sim_pool.execute_for_session("conv-A", "x += 50\nprint(x)", turn_id="turn-0")
    assert r1["container_slot"] == r2["container_slot"] == 0
    assert r2["stdout"].strip() == "150"

    # Test 7: Conversation B cannot read Conversation A's variable `x`
    rb = sim_pool.execute_for_session("conv-B", "print(x)", turn_id="turn-0")
    assert rb["container_slot"] == 1
    assert rb["status"] == "error"
    assert rb["error_type"] == "NameError"

    # Test 8: Follow-up turn on Conversation A retains container 0 & namespace
    r3 = sim_pool.execute_for_session("conv-A", "print(x * 2)", turn_id="turn-1")
    assert r3["container_slot"] == 0
    assert r3["stdout"].strip() == "300"


# -------------------------------------------------------------------------
# Test 9: Session cleanup removes namespace/dir/mapping & protects busy chats
# -------------------------------------------------------------------------
def test_9_session_cleanup_and_busy_protection(sim_pool):
    sim_pool.execute_for_session("conv-A", "secret = 42", turn_id="turn-0")
    assert sim_pool.get_session_container("conv-A") == 0

    # Simulate an in-flight execution: cleaner must refuse to delete it
    sim_pool.registry._inflight_sessions["conv-A"] = 1
    assert sim_pool.cleanup_session("conv-A") is False
    assert sim_pool.get_session_container("conv-A") == 0
    sim_pool.registry._inflight_sessions.pop("conv-A", None)

    # Once idle, cleanup purges mapping, directory, and Python namespace
    assert sim_pool.cleanup_session("conv-A") is True
    assert sim_pool.get_session_container("conv-A") is None

    # Re-running conv-A starts a fresh namespace without `secret`
    res = sim_pool.execute_for_session("conv-A", "print(secret)", turn_id="turn-1")
    assert res["status"] == "error"
    assert res["error_type"] == "NameError"


# -------------------------------------------------------------------------
# Test 10: Worker failure isolation & automatic recovery
# -------------------------------------------------------------------------
def test_10_worker_failure_isolation(sim_pool):
    sim_pool.containers[0].crash_on_token = "TRIGGER_OOM"

    sim_pool.allocate_session("conv-A")  # slot 0
    sim_pool.allocate_session("conv-B")  # slot 1

    crash_res = sim_pool.execute_for_session("conv-A", "TRIGGER_OOM = True")
    assert crash_res["status"] == "error"
    assert crash_res["error_type"] == "SandboxWorkerCrash"
    assert sim_pool.containers[0].restarts == 1

    # Container 1 (conv-B) is completely unaffected
    ok_b = sim_pool.execute_for_session("conv-B", "print('still alive')")
    assert ok_b["status"] == "success"
    assert ok_b["stdout"].strip() == "still alive"

    # Container 0 accepts new code immediately after restart
    ok_a_after = sim_pool.execute_for_session("conv-A", "print('recovered')")
    assert ok_a_after["status"] == "success"
    assert ok_a_after["stdout"].strip() == "recovered"


# -------------------------------------------------------------------------
# Test 11: Shared Groq client concurrency & bounded 429 retry handling
# -------------------------------------------------------------------------
def test_11_groq_provider_concurrency_and_rate_limit_retries(monkeypatch):
    import groq
    import httpx
    from packages.agent.llm.groq_provider import GroqProvider, GroqRateLimiter

    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    limiter = GroqRateLimiter(max_concurrency=2)
    provider = GroqProvider(rate_limiter=limiter)
    provider.backoff_base = 0.02
    provider.backoff_max = 0.05

    active_calls = 0
    max_concurrent_calls = 0
    attempts_by_prompt: dict[str, int] = {}
    lock = threading.Lock()

    class FakeUsage:
        prompt_tokens = 10
        completion_tokens = 5

    class FakeMessage:
        def __init__(self, content):
            self.content = content

    class FakeChoice:
        def __init__(self, content):
            self.message = FakeMessage(content)

    class FakeResponse:
        def __init__(self, content):
            self.choices = [FakeChoice(content)]
            self.usage = FakeUsage()

    def fake_create(**kwargs):
        nonlocal active_calls, max_concurrent_calls
        prompt = kwargs["messages"][0]["content"]
        with lock:
            active_calls += 1
            max_concurrent_calls = max(max_concurrent_calls, active_calls)
            count = attempts_by_prompt.get(prompt, 0) + 1
            attempts_by_prompt[prompt] = count
        try:
            time.sleep(0.05)
            if prompt == "prompt-rate-limited" and count == 1:
                req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
                resp = httpx.Response(429, request=req, headers={"retry-after": "0.02"})
                raise groq.RateLimitError("rate limit", response=resp, body=None)
            return FakeResponse(f"reply:{prompt}")
        finally:
            with lock:
                active_calls -= 1

    monkeypatch.setattr(provider.client.chat.completions, "create", fake_create)

    prompts = ["prompt-1", "prompt-2", "prompt-rate-limited", "prompt-4"]
    results: dict[str, str] = {}

    def worker(p):
        results[p] = provider.generate(p)

    threads = [threading.Thread(target=worker, args=(p,)) for p in prompts]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert max_concurrent_calls <= 2
    assert results["prompt-rate-limited"] == "reply:prompt-rate-limited"
    assert attempts_by_prompt["prompt-rate-limited"] == 2
    assert len(results) == 4


# -------------------------------------------------------------------------
# Test 12: Simulated workload invariants (max_workflows <= 2, max_exec/container <= 1)
# -------------------------------------------------------------------------
def test_12_workload_concurrency_invariants(isolated_api, sim_pool, monkeypatch):
    import apps.api.conversations as conversations

    active_workflows = 0
    max_active_workflows = 0
    active_per_slot = {0: 0, 1: 0}
    max_per_slot = {0: 0, 1: 0}
    observed_values: dict[str, str] = {}
    lock = threading.Lock()

    orig_send = [c.send_command for c in sim_pool.containers]

    for idx, container in enumerate(sim_pool.containers):
        def make_wrapped(slot_idx, fn):
            def wrapped(payload, on_acquired=None):
                def track_acquire():
                    with lock:
                        active_per_slot[slot_idx] += 1
                        max_per_slot[slot_idx] = max(
                            max_per_slot[slot_idx], active_per_slot[slot_idx]
                        )
                    if on_acquired:
                        on_acquired()

                try:
                    return fn(payload, on_acquired=track_acquire)
                finally:
                    with lock:
                        active_per_slot[slot_idx] -= 1
            return wrapped

        container.send_command = make_wrapped(idx, orig_send[idx])

    class MultiConvGraph:
        def stream(self, initial_state, stream_mode="updates"):
            nonlocal active_workflows, max_active_workflows
            cid = initial_state["conversation_id"]
            with lock:
                active_workflows += 1
                max_active_workflows = max(max_active_workflows, active_workflows)
            try:
                sim_pool.execute_for_session(cid, f"tag = '{cid}'")
                res = sim_pool.execute_for_session(cid, "print(tag)")
                with lock:
                    observed_values[cid] = res["stdout"].strip()
                yield {"finish": {"status": "completed"}}
            finally:
                with lock:
                    active_workflows -= 1

    monkeypatch.setattr(conversations, "get_graph", lambda: (MultiConvGraph(), None))

    jobs = []
    for i in range(6):
        r = isolated_api.post(
            "/api/conversations", json={"task": f"job-{i}", "dataset": "demo"}
        ).json()
        jobs.append((r["conversation_id"], r["turn_id"]))

    for cid, tid in jobs:
        _wait_turn_status(isolated_api, cid, tid, {"completed"}, timeout=8.0)

    assert max_active_workflows <= 2
    assert max_per_slot[0] <= 1
    assert max_per_slot[1] <= 1
    # Every conversation retrieved its own isolated tag without cross-contamination
    for cid, _ in jobs:
        assert observed_values[cid] == cid
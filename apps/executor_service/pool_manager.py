import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import boto3
from botocore.config import Config

from packages.observability.otel import get_meter

IMAGE_NAME = os.getenv("SANDBOX_IMAGE", "geo-agent-sandbox:dev")
POOL_SIZE = int(os.getenv("SANDBOX_POOL_SIZE", "2"))
MEMORY_LIMIT = os.getenv("SANDBOX_MEMORY_LIMIT", "1g")
SWAP_LIMIT = os.getenv("SANDBOX_SWAP_LIMIT", "1g")
CPU_LIMIT = os.getenv("SANDBOX_CPU_LIMIT", "1.0")
PIDS_LIMIT = os.getenv("SANDBOX_PIDS_LIMIT", "64")
IDLE_TTL_SECONDS = int(os.getenv("SANDBOX_IDLE_TTL_SECONDS", "900"))  # 15 minutes

PROJECT_ROOT = Path(os.path.abspath(".")).resolve()
INPUT_DIR = PROJECT_ROOT / "data" / "raw"
PROJECTS_HOST_DIR = PROJECT_ROOT / "data" / "sandbox_projects"

S3_BUCKET = os.getenv("S3_ARTIFACTS_BUCKET", "").strip()
AWS_REGION = os.getenv("AWS_REGION", "ap-south-1")

_exec_meter = get_meter("geo-agent.executor")
_active_exec_gauge = _exec_meter.create_up_down_counter(
    name="geo_agent.executor.active_executions",
    description="Currently executing Python commands per container slot",
    unit="1",
)
_exec_queue_depth_gauge = _exec_meter.create_up_down_counter(
    name="geo_agent.executor.container_queue_depth",
    description="Waiting + active commands per container slot",
    unit="1",
)
_session_alloc_counter = _exec_meter.create_counter(
    name="geo_agent.executor.session_allocations",
    description="New persistent session allocations by container slot",
    unit="1",
)
_active_sessions_gauge = _exec_meter.create_up_down_counter(
    name="geo_agent.executor.active_sessions",
    description="Count of active persistent sessions per container slot",
    unit="1",
)
_exec_wait_hist = _exec_meter.create_histogram(
    name="geo_agent.executor.sandbox_wait_seconds",
    description="Time spent waiting for container exec_lock",
    unit="s",
)
_exec_duration_hist = _exec_meter.create_histogram(
    name="geo_agent.executor.sandbox_duration_seconds",
    description="Python worker execution duration inside container",
    unit="s",
)
_worker_crash_counter = _exec_meter.create_counter(
    name="geo_agent.executor.worker_crashes",
    description="Count of sandbox worker crashes/restarts per container slot",
    unit="1",
)


class SessionAllocationRegistry:
    """
    Thread-safe, load-aware session allocation registry preserving strict
    conversation-to-container affinity across chunks and turns.
    """

    def __init__(self, pool_size: int):
        self.pool_size = pool_size
        self._lock = threading.Lock()
        self._session_to_container: dict[str, int] = {}
        self._container_sessions: dict[int, set[str]] = {
            slot: set() for slot in range(pool_size)
        }
        self._queued_executions: dict[int, int] = {
            slot: 0 for slot in range(pool_size)
        }
        self._active_executions: dict[int, int] = {
            slot: 0 for slot in range(pool_size)
        }
        self._inflight_sessions: dict[str, int] = {}

    def get_session_container(self, conversation_id: str) -> int | None:
        with self._lock:
            return self._session_to_container.get(conversation_id)

    def allocate_session(
        self,
        conversation_id: str,
        reserve_execution: bool = False,
    ) -> int:
        """
        Return the container slot assigned to `conversation_id`.
        If `conversation_id` is new, atomically allocate the least-loaded
        container (accounting for both queued executions and resident
        persistent sessions) and bind the session permanently until cleanup.
        """
        with self._lock:
            existing = self._session_to_container.get(conversation_id)
            if existing is not None:
                if reserve_execution:
                    self._queued_executions[existing] += 1
                    self._inflight_sessions[conversation_id] = (
                        self._inflight_sessions.get(conversation_id, 0) + 1
                    )
                    _exec_queue_depth_gauge.add(1, {"slot": str(existing)})
                return existing

            best_slot = min(
                range(self.pool_size),
                key=lambda s: (
                    self._queued_executions[s],
                    len(self._container_sessions[s]),
                    s,
                ),
            )

            self._session_to_container[conversation_id] = best_slot
            self._container_sessions[best_slot].add(conversation_id)
            _session_alloc_counter.add(1, {"slot": str(best_slot)})
            _active_sessions_gauge.add(1, {"slot": str(best_slot)})

            if reserve_execution:
                self._queued_executions[best_slot] += 1
                self._inflight_sessions[conversation_id] = 1
                _exec_queue_depth_gauge.add(1, {"slot": str(best_slot)})

            return best_slot

    def mark_execution_started(self, slot: int) -> None:
        with self._lock:
            self._active_executions[slot] += 1
            _active_exec_gauge.add(1, {"slot": str(slot)})

    def mark_execution_finished(self, conversation_id: str, slot: int) -> None:
        with self._lock:
            self._active_executions[slot] = max(0, self._active_executions[slot] - 1)
            self._queued_executions[slot] = max(0, self._queued_executions[slot] - 1)
            _active_exec_gauge.add(-1, {"slot": str(slot)})
            _exec_queue_depth_gauge.add(-1, {"slot": str(slot)})

            remaining = self._inflight_sessions.get(conversation_id, 0) - 1
            if remaining <= 0:
                self._inflight_sessions.pop(conversation_id, None)
            else:
                self._inflight_sessions[conversation_id] = remaining

    def is_session_busy(self, conversation_id: str) -> bool:
        with self._lock:
            return self._inflight_sessions.get(conversation_id, 0) > 0

    def release_session(self, conversation_id: str) -> int | None:
        """
        Atomically remove `conversation_id` from the allocation registry if
        it has no active or queued executions. Returns the previously assigned
        slot (or None if unassigned or currently busy).
        """
        with self._lock:
            if self._inflight_sessions.get(conversation_id, 0) > 0:
                return None

            slot = self._session_to_container.pop(conversation_id, None)
            if slot is not None:
                self._container_sessions[slot].discard(conversation_id)
                _active_sessions_gauge.add(-1, {"slot": str(slot)})
            return slot

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "session_to_container": dict(self._session_to_container),
                "sessions_per_container": {
                    s: len(cids) for s, cids in self._container_sessions.items()
                },
                "active_executions": dict(self._active_executions),
                "queued_executions": dict(self._queued_executions),
            }


class WarmContainer:
    """Represents one persistent warmed Docker container with one Python worker."""

    def __init__(self, slot: int):
        self.slot = slot
        self.container_name = f"geo-agent-pool-{slot}"
        self.worker_process: subprocess.Popen | None = None
        self.exec_lock = threading.Lock()

    def start(self):
        subprocess.run(
            ["docker", "rm", "-f", self.container_name],
            capture_output=True,
            text=True,
        )

        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                self.container_name,
                "--network",
                "none",
                "--memory",
                MEMORY_LIMIT,
                "--memory-swap",
                SWAP_LIMIT,
                "--cpus",
                CPU_LIMIT,
                "--pids-limit",
                PIDS_LIMIT,
                "--mount",
                f"type=bind,source={INPUT_DIR},target=/sandbox/input,readonly",
                "--mount",
                f"type=bind,source={PROJECTS_HOST_DIR},target=/sandbox/projects",
                IMAGE_NAME,
                "python",
                "-c",
                "import time; time.sleep(86400)",
            ],
            capture_output=True,
            text=True,
            check=True,
        )

        subprocess.run(
            [
                "docker",
                "cp",
                str(PROJECT_ROOT / "packages" / "execution" / "worker.py"),
                f"{self.container_name}:/sandbox/worker.py",
            ],
            check=True,
        )

        self.worker_process = subprocess.Popen(
            [
                "docker",
                "exec",
                "-i",
                self.container_name,
                "python",
                "-u",
                "/sandbox/worker.py",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

    def send_command(
        self,
        payload: dict,
        on_acquired=None,
    ) -> dict:
        wait_start = time.perf_counter()
        with self.exec_lock:
            wait_elapsed = time.perf_counter() - wait_start
            _exec_wait_hist.record(wait_elapsed, {"slot": str(self.slot)})

            if on_acquired is not None:
                on_acquired()

            if self.worker_process is None or self.worker_process.poll() is not None:
                _worker_crash_counter.add(1, {"slot": str(self.slot)})
                self.start()

            try:
                self.worker_process.stdin.write(json.dumps(payload) + "\n")
                self.worker_process.stdin.flush()
                line = self.worker_process.stdout.readline()
            except Exception as e:
                _worker_crash_counter.add(1, {"slot": str(self.slot)})
                self.start()
                return {
                    "status": "error",
                    "stdout": "",
                    "stderr": "",
                    "error_type": "SandboxWorkerCrash",
                    "error_message": f"Sandbox worker I/O failure ({e}); container restarted.",
                }

            if not line:
                _worker_crash_counter.add(1, {"slot": str(self.slot)})
                self.start()
                return {
                    "status": "error",
                    "stdout": "",
                    "stderr": "",
                    "error_type": "SandboxWorkerCrash",
                    "error_message": "Sandbox worker terminated unexpectedly (possible memory limit exceeded).",
                }

            return json.loads(line)

    def stop(self):
        if self.worker_process is not None:
            self.worker_process.terminate()
            self.worker_process.wait(timeout=5)
            self.worker_process = None

        subprocess.run(
            ["docker", "rm", "-f", self.container_name],
            capture_output=True,
            text=True,
        )


class SandboxPoolManager:
    """
    Manages a fixed pool of warmed containers with load-aware sticky session
    allocation, S3 artifact uploads, and a background idle cleaner daemon.
    """

    def __init__(self, pool_size: int = POOL_SIZE):
        INPUT_DIR.mkdir(parents=True, exist_ok=True)
        PROJECTS_HOST_DIR.mkdir(parents=True, exist_ok=True)

        self.containers: list[WarmContainer] = [
            WarmContainer(slot) for slot in range(pool_size)
        ]
        self.registry = SessionAllocationRegistry(pool_size=pool_size)
        self.last_activity: dict[str, float] = {}
        self.activity_lock = threading.Lock()
        self._stop_cleaner = threading.Event()
        self._cleaner_thread: threading.Thread | None = None

        self.s3 = (
            boto3.client(
                "s3",
                region_name=AWS_REGION,
                config=Config(signature_version="s3v4"),
            )
            if S3_BUCKET
            else None
        )

    def start(self):
        for container in self.containers:
            container.start()

        self._cleaner_thread = threading.Thread(
            target=self._cleaner_loop, daemon=True
        )
        self._cleaner_thread.start()

    def stop(self):
        self._stop_cleaner.set()
        if self._cleaner_thread is not None:
            self._cleaner_thread.join(timeout=3)
        for container in self.containers:
            container.stop()

    def allocate_session(self, conversation_id: str) -> int:
        return self.registry.allocate_session(conversation_id, reserve_execution=False)

    def get_session_container(self, conversation_id: str) -> int | None:
        return self.registry.get_session_container(conversation_id)

    def _touch_session(self, conversation_id: str):
        with self.activity_lock:
            self.last_activity[conversation_id] = time.time()

    def _snapshot_outputs(self, output_dir: Path) -> dict[str, float]:
        if not output_dir.exists():
            return {}
        return {
            p.name: p.stat().st_mtime
            for p in output_dir.iterdir()
            if p.is_file()
        }

    def _upload_artifacts_to_s3(
        self,
        conversation_id: str,
        turn_id: str,
        output_dir: Path,
        changed_files: list[str],
    ) -> tuple[list[str], list[dict]]:
        artifact_uris: list[str] = []
        presigned_items: list[dict] = []

        for filename in sorted(changed_files):
            local_path = output_dir / filename
            if not local_path.exists():
                continue

            if self.s3 and S3_BUCKET:
                s3_key = f"artifacts/{conversation_id}/{turn_id}/{filename}"
                self.s3.upload_file(str(local_path), S3_BUCKET, s3_key)
                presigned_url = self.s3.generate_presigned_url(
                    "get_object",
                    Params={"Bucket": S3_BUCKET, "Key": s3_key},
                    ExpiresIn=3600,
                )
                s3_uri = f"s3://{S3_BUCKET}/{s3_key}"
                artifact_uris.append(s3_uri)
                presigned_items.append(
                    {
                        "filename": filename,
                        "s3_uri": s3_uri,
                        "presigned_url": presigned_url,
                    }
                )
            else:
                artifact_uris.append(str(local_path))

        return artifact_uris, presigned_items

    def execute_for_session(
        self,
        conversation_id: str,
        code: str,
        turn_id: str = "default",
        timeout: float = 60.0,
    ) -> dict:
        slot = self.registry.allocate_session(conversation_id, reserve_execution=True)
        container = self.containers[slot]
        self._touch_session(conversation_id)

        project_host_dir = PROJECTS_HOST_DIR / conversation_id
        output_host_dir = project_host_dir / "output"
        output_host_dir.mkdir(parents=True, exist_ok=True)

        before = self._snapshot_outputs(output_host_dir)
        exec_started = False

        def _on_lock_acquired():
            nonlocal exec_started
            exec_started = True
            self.registry.mark_execution_started(slot)

        start = time.perf_counter()
        try:
            raw_result = container.send_command(
                {
                    "action": "execute",
                    "conversation_id": conversation_id,
                    "code": code,
                    "timeout": timeout,
                },
                on_acquired=_on_lock_acquired,
            )
        finally:
            if not exec_started:
                # Ensure gauge balance if send_command failed before on_acquired
                self.registry.mark_execution_started(slot)
            self.registry.mark_execution_finished(conversation_id, slot)
            self._touch_session(conversation_id)

        elapsed = time.perf_counter() - start
        status = raw_result.get("status", "error")
        _exec_duration_hist.record(elapsed, {"slot": str(slot), "status": status})

        after = self._snapshot_outputs(output_host_dir)
        changed_files = [
            fname
            for fname, mtime in after.items()
            if fname not in before or mtime > before[fname]
        ]

        artifact_uris, presigned_items = self._upload_artifacts_to_s3(
            conversation_id=conversation_id,
            turn_id=turn_id,
            output_dir=output_host_dir,
            changed_files=changed_files,
        )

        return {
            "status": status,
            "stdout": raw_result.get("stdout", ""),
            "stderr": raw_result.get("stderr", ""),
            "error_type": raw_result.get("error_type"),
            "error_message": raw_result.get("error_message"),
            "execution_time": elapsed,
            "artifacts": artifact_uris,
            "artifact_urls": presigned_items,
            "container_slot": container.slot,
        }

    def execute(
        self,
        conversation_id: str,
        turn_id: str,
        code: str,
        timeout: float = 60.0,
    ) -> dict:
        return self.execute_for_session(
            conversation_id=conversation_id,
            code=code,
            turn_id=turn_id,
            timeout=timeout,
        )

    def cleanup_session(self, conversation_id: str) -> bool:
        if self.registry.is_session_busy(conversation_id):
            return False

        slot = self.registry.release_session(conversation_id)
        if slot is not None:
            container = self.containers[slot]
            try:
                container.send_command(
                    {"action": "cleanup", "conversation_id": conversation_id}
                )
            except Exception:
                pass

        project_host_dir = PROJECTS_HOST_DIR / conversation_id
        if project_host_dir.exists():
            shutil.rmtree(project_host_dir, ignore_errors=True)

        with self.activity_lock:
            self.last_activity.pop(conversation_id, None)

        return True

    def _cleaner_loop(self):
        """Purge sandbox project directories idle for > IDLE_TTL_SECONDS."""
        while not self._stop_cleaner.wait(timeout=60):
            now = time.time()
            with self.activity_lock:
                expired = [
                    cid
                    for cid, ts in self.last_activity.items()
                    if (now - ts) > IDLE_TTL_SECONDS
                    and not self.registry.is_session_busy(cid)
                ]

            for cid in expired:
                if self.cleanup_session(cid):
                    print(f"[CLEANER] Purged idle sandbox session: {cid}")

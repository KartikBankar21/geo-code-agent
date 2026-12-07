import asyncio
import json
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from apps.api import config, storage
from apps.api.datasets import _discover_dataset
from apps.api.schemas import (
    ContinueConversationRequest,
    ContinueConversationResponse,
    ConversationCreateRequest,
    ConversationCreateResponse,
    ConversationDetail,
    ConversationListResponse,
    TurnSummary,
)
from packages.observability.otel import get_meter

router = APIRouter(prefix="/api/conversations", tags=["conversations"])

MAX_CONCURRENT_WORKFLOWS = max(1, int(os.getenv("MAX_CONCURRENT_WORKFLOWS", "2")))

_api_meter = get_meter("geo-agent.api")
_active_workflows_gauge = _api_meter.create_up_down_counter(
    name="geo_agent.api.active_workflows",
    description="Number of LangGraph workflows currently executing",
    unit="1",
)
_queue_depth_gauge = _api_meter.create_up_down_counter(
    name="geo_agent.api.workflow_queue_depth",
    description="Number of turns waiting in the API workflow scheduler",
    unit="1",
)
_queue_wait_hist = _api_meter.create_histogram(
    name="geo_agent.api.workflow_queue_wait_seconds",
    description="Time a workflow turn spent queued before starting execution",
    unit="s",
)
_workflow_duration_hist = _api_meter.create_histogram(
    name="geo_agent.api.workflow_duration_seconds",
    description="End-to-end LangGraph turn execution duration",
    unit="s",
)
_failed_workflows_counter = _api_meter.create_counter(
    name="geo_agent.api.failed_workflows",
    description="Count of workflow turns ending in failed status",
    unit="1",
)


@dataclass
class LiveTurn:
    """In-memory buffer for a turn's events while it is queued or running."""

    events: list[dict[str, Any]] = field(default_factory=list)
    status: str = "queued"
    error: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


LIVE_TURNS: dict[str, LiveTurn] = {}


class BoundedWorkflowScheduler:
    """
    Bounded workflow worker pool with global concurrency limit (default 2)
    and strict per-conversation FIFO serialization.

    A queued follow-up turn for an already-active conversation waits in its
    per-conversation queue without consuming one of the global worker slots.
    """

    def __init__(self, max_workers: int = MAX_CONCURRENT_WORKFLOWS):
        self.max_workers = max_workers
        self._cond = threading.Condition()
        self._active_workflows = 0
        self._active_conversations: set[str] = set()
        self._conversation_queues: dict[str, deque[str]] = {}
        self._ready_conversations: deque[str] = deque()
        self._enqueued_at: dict[str, float] = {}
        self._shutdown = False
        self._workers: list[threading.Thread] = []

    def start(self) -> None:
        with self._cond:
            alive = [t for t in self._workers if t.is_alive()]
            if len(alive) == self.max_workers and not self._shutdown:
                return

            self._shutdown = False
            self._workers = []
            for idx in range(self.max_workers):
                t = threading.Thread(
                    target=self._worker_loop,
                    name=f"geo-workflow-worker-{idx}",
                    daemon=True,
                )
                t.start()
                self._workers.append(t)

    def shutdown(self, timeout: float = 5.0) -> None:
        with self._cond:
            self._shutdown = True
            self._cond.notify_all()
            workers = list(self._workers)

        for t in workers:
            t.join(timeout=timeout)

        with self._cond:
            self._workers = []
            self._active_workflows = 0
            self._active_conversations.clear()
            self._conversation_queues.clear()
            self._ready_conversations.clear()
            self._enqueued_at.clear()

    def submit(self, conversation_id: str, turn_id: str) -> None:
        with self._cond:
            q = self._conversation_queues.get(conversation_id)
            if q is None:
                q = deque()
                self._conversation_queues[conversation_id] = q
                if conversation_id not in self._active_conversations:
                    self._ready_conversations.append(conversation_id)
            elif not q and conversation_id not in self._active_conversations:
                self._ready_conversations.append(conversation_id)

            q.append(turn_id)
            self._enqueued_at[turn_id] = time.perf_counter()
            _queue_depth_gauge.add(1)
            self._cond.notify()

    def cancel_conversation(self, conversation_id: str) -> list[str]:
        """Remove any not-yet-started turns for a deleted conversation."""
        removed: list[str] = []
        with self._cond:
            q = self._conversation_queues.pop(conversation_id, None)
            if q:
                removed = list(q)
                for tid in removed:
                    self._enqueued_at.pop(tid, None)
                    _queue_depth_gauge.add(-1)
            try:
                self._ready_conversations.remove(conversation_id)
            except ValueError:
                pass
        return removed

    def stats(self) -> dict[str, int]:
        with self._cond:
            queued_turns = sum(len(q) for q in self._conversation_queues.values())
            return {
                "max_workers": self.max_workers,
                "active_workflows": self._active_workflows,
                "active_conversations": len(self._active_conversations),
                "queued_turns": queued_turns,
            }

    def _acquire_next(self) -> tuple[str, str] | None:
        with self._cond:
            while not self._shutdown:
                while (
                    self._active_workflows < self.max_workers
                    and self._ready_conversations
                ):
                    conv_id = self._ready_conversations.popleft()
                    q = self._conversation_queues.get(conv_id)
                    if not q:
                        self._conversation_queues.pop(conv_id, None)
                        continue

                    turn_id = q.popleft()
                    if not q:
                        self._conversation_queues.pop(conv_id, None)

                    enqueued_ts = self._enqueued_at.pop(turn_id, None)
                    if enqueued_ts is not None:
                        _queue_wait_hist.record(max(0.0, time.perf_counter() - enqueued_ts))

                    _queue_depth_gauge.add(-1)
                    self._active_workflows += 1
                    self._active_conversations.add(conv_id)
                    _active_workflows_gauge.add(1)
                    return conv_id, turn_id

                self._cond.wait()

            return None

    def _release(self, conversation_id: str) -> None:
        with self._cond:
            self._active_workflows = max(0, self._active_workflows - 1)
            self._active_conversations.discard(conversation_id)
            _active_workflows_gauge.add(-1)

            q = self._conversation_queues.get(conversation_id)
            if q:
                self._ready_conversations.append(conversation_id)
            else:
                self._conversation_queues.pop(conversation_id, None)

            self._cond.notify_all()

    def _worker_loop(self) -> None:
        while True:
            item = self._acquire_next()
            if item is None:
                break

            conv_id, turn_id = item
            try:
                _run_turn(turn_id)
            except Exception:
                # Defensive catch so an unexpected error never kills the worker thread
                pass
            finally:
                self._release(conv_id)


_scheduler = BoundedWorkflowScheduler(max_workers=MAX_CONCURRENT_WORKFLOWS)

_graph = None
_graph_error: str | None = None
_graph_lock = threading.Lock()


def get_graph():
    """Build the compiled LangGraph agent once, lazily and thread-safely."""
    global _graph, _graph_error

    with _graph_lock:
        if _graph is None and _graph_error is None:
            try:
                from packages.agent.graph import build_graph

                _graph = build_graph()
            except Exception as e:
                _graph_error = str(e)

        return _graph, _graph_error


def graph_already_built() -> bool:
    return _graph is not None


def start_worker():
    """Start the bounded workflow worker pool."""
    _scheduler.start()


def shutdown_worker():
    """Stop the bounded workflow worker pool."""
    _scheduler.shutdown(timeout=5.0)


def get_scheduler_stats() -> dict[str, int]:
    return _scheduler.stats()


def _build_event(
    node_name: str,
    node_output: dict[str, Any],
    prior_docs: int,
    prior_observations: int,
) -> dict[str, Any]:
    """Turn a raw LangGraph node update into a UI-friendly event."""

    if node_name == "agent_decide":
        decision = node_output.get("agent_decision", {})
        return {
            "node": node_name,
            "type": "decision",
            "data": {
                "iteration": node_output.get("iteration"),
                "action": decision.get("action"),
                "reason": decision.get("reason"),
                "query": decision.get("query"),
                "path": decision.get("path"),
                "layer": decision.get("layer"),
            },
        }

    if node_name == "search_docs":
        all_docs = node_output.get("retrieved_docs", [])
        new_docs = all_docs[prior_docs:]
        return {
            "node": node_name,
            "type": "docs_retrieved",
            "data": {
                "new_docs": [
                    {
                        "title": d.get("title"),
                        "score": d.get("score"),
                        "source": d.get("source"),
                        "library": d.get("library"),
                    }
                    for d in new_docs
                ],
                "total_docs": len(all_docs),
            },
        }

    if node_name == "list_layers":
        new_obs = node_output.get("dataset_observations", [])[prior_observations:]
        latest = new_obs[-1] if new_obs else {}
        return {
            "node": node_name,
            "type": "layers_listed",
            "data": {"layers": latest.get("layers", [])},
        }

    if node_name == "inspect_layer":
        new_obs = node_output.get("dataset_observations", [])[prior_observations:]
        latest = new_obs[-1] if new_obs else {}
        return {
            "node": node_name,
            "type": "layer_inspected",
            "data": {
                "layer": latest.get("layer"),
                "result": latest.get("result", {}),
            },
        }

    if node_name == "generate_code":
        return {
            "node": node_name,
            "type": "code_generated",
            "data": {"code": node_output.get("generated_code", "")},
        }

    if node_name == "validate_code":
        return {
            "node": node_name,
            "type": "validation_result",
            "data": node_output.get("validation_result", {}),
        }

    if node_name == "execute_code":
        execution_result = node_output.get("execution_result")

        if execution_result is None:
            data = {
                "skipped": True,
                "reason": "Validation failed; execution was skipped.",
            }
        else:
            data = execution_result

        return {"node": node_name, "type": "execution_result", "data": data}

    if node_name == "finish":
        return {"node": node_name, "type": "finished", "data": {}}

    return {"node": node_name, "type": "update", "data": node_output}


def _summarize_turn_for_context(turn: dict) -> str:
    """One compact block describing a prior turn, for the follow-up prompt."""

    execution = turn.get("execution_result") or {}
    status = execution.get("status", turn.get("status", "unknown"))

    lines = [
        f'Step {turn["turn_index"] + 1} task: "{turn["task"]}"',
        f"Step {turn['turn_index'] + 1} outcome: {status}",
    ]

    artifacts = turn.get("artifacts") or []
    if artifacts:
        lines.append(f"Step {turn['turn_index'] + 1} produced: {', '.join(artifacts)}")

    stdout = (execution.get("stdout") or "").strip()
    if stdout:
        lines.append(f"Step {turn['turn_index'] + 1} output: {stdout[:500]}")

    error_message = execution.get("error_message") or turn.get("error")
    if error_message:
        lines.append(f"Step {turn['turn_index'] + 1} error: {error_message}")

    return "\n".join(lines)


def _build_composite_task(conversation_id: str, current_turn_id: str, current_task: str) -> str:
    conversation = storage.get_conversation(conversation_id)
    if conversation is None:
        return current_task

    prior_turns = [
        t for t in conversation["turns"] if t["id"] != current_turn_id
    ]

    if not prior_turns:
        return current_task

    summary_blocks = [_summarize_turn_for_context(t) for t in prior_turns]

    return (
        "CONVERSATION SO FAR (earlier steps in this same session, on the "
        "same dataset):\n\n"
        + "\n\n".join(summary_blocks)
        + "\n\nCURRENT TASK (what to do now, possibly building on the "
        "above):\n"
        + current_task
    )


def _run_turn(turn_id: str):
    start_ts = time.perf_counter()
    turn = storage.get_turn(turn_id)
    if turn is None:
        LIVE_TURNS.pop(turn_id, None)
        return

    conversation = storage.get_conversation(turn["conversation_id"])
    if conversation is None:
        LIVE_TURNS.pop(turn_id, None)
        return

    live = LIVE_TURNS.setdefault(turn_id, LiveTurn())

    graph, error = get_graph()

    if graph is None:
        message = f"Agent could not be initialized: {error}"
        storage.update_turn(turn_id, status="failed", error=message)
        with live.lock:
            live.status = "failed"
            live.error = message
        _failed_workflows_counter.add(1, {"reason": "graph_init_error"})
        _workflow_duration_hist.record(time.perf_counter() - start_ts, {"status": "failed"})
        return

    # Refresh seed docs/observations from any prior turn that completed while queued
    if turn["turn_index"] > 0:
        turn = storage.refresh_turn_seed_context(turn_id)

    storage.update_turn(turn_id, status="running")
    with live.lock:
        live.status = "running"

    composite_task = _build_composite_task(
        conversation["id"], turn_id, turn["task"]
    )

    initial_state = {
        "task": composite_task,
        "dataset_host_path": conversation["dataset_host_path"],
        "dataset_sandbox_path": conversation["dataset_sandbox_path"],
        "messages": [],
        "retrieved_docs": turn["retrieved_docs"],
        "dataset_observations": turn["dataset_observations"],
        "iteration": 0,
        "conversation_id": conversation["id"],
        "turn_id": turn_id,
    }

    accumulated: dict[str, Any] = dict(initial_state)

    try:
        for update in graph.stream(initial_state, stream_mode="updates"):
            for node_name, node_output in update.items():
                if node_output is None:
                    node_output = {}

                prior_docs = len(accumulated.get("retrieved_docs", []))
                prior_observations = len(accumulated.get("dataset_observations", []))

                accumulated.update(node_output)

                event = _build_event(
                    node_name, node_output, prior_docs, prior_observations
                )

                with live.lock:
                    live.events.append(event)

                turn_updates: dict[str, Any] = {"events": live.events}

                if "generated_code" in accumulated:
                    turn_updates["generated_code"] = accumulated["generated_code"]
                if "validation_result" in accumulated:
                    turn_updates["validation_result"] = accumulated["validation_result"]
                if accumulated.get("execution_result") is not None:
                    turn_updates["execution_result"] = accumulated["execution_result"]
                    if accumulated["execution_result"].get("artifacts"):
                        turn_updates["artifacts"] = accumulated["execution_result"]["artifacts"]
                if "retrieved_docs" in accumulated:
                    turn_updates["retrieved_docs"] = accumulated["retrieved_docs"]
                if "dataset_observations" in accumulated:
                    turn_updates["dataset_observations"] = accumulated["dataset_observations"]

                storage.update_turn(turn_id, **turn_updates)

        storage.update_turn(turn_id, status="completed")
        with live.lock:
            live.status = "completed"
        _workflow_duration_hist.record(time.perf_counter() - start_ts, {"status": "completed"})

    except Exception as e:
        message = str(e)
        storage.update_turn(turn_id, status="failed", error=message, events=live.events)
        with live.lock:
            live.status = "failed"
            live.error = message
            live.events.append({"node": "server", "type": "error", "data": {"message": message}})
        _failed_workflows_counter.add(1, {"reason": "execution_exception"})
        _workflow_duration_hist.record(time.perf_counter() - start_ts, {"status": "failed"})


def _resolve_dataset_file(dataset_name: str, filename: str | None):
    dataset_dir = config.RAW_DIR / dataset_name

    if not dataset_dir.exists():
        raise HTTPException(404, f"Dataset '{dataset_name}' not found.")

    dataset = _discover_dataset(dataset_dir)

    if not dataset.files:
        raise HTTPException(404, f"Dataset '{dataset_name}' has no vector files.")

    if filename:
        matches = [f for f in dataset.files if f.filename == filename]

        if not matches:
            raise HTTPException(
                404, f"File '{filename}' not found in dataset '{dataset_name}'."
            )

        return matches[0]

    return dataset.files[0]


def _title_from_task(task: str, max_length: int = 60) -> str:
    task = " ".join(task.split())

    if len(task) <= max_length:
        return task

    return task[: max_length - 1].rstrip() + "…"


@router.post("", response_model=ConversationCreateResponse)
def create_conversation(payload: ConversationCreateRequest):
    """Start a new GIS workflow chat against a dataset."""

    target = _resolve_dataset_file(payload.dataset, payload.file)

    if target.sandbox_path is None:
        raise HTTPException(
            400,
            "Selected file is not under data/raw and is not reachable "
            "from inside the sandbox.",
        )

    conversation = storage.create_conversation(
        dataset_host_path=target.host_path,
        dataset_sandbox_path=target.sandbox_path,
        title=_title_from_task(payload.task),
    )

    turn = storage.create_turn(conversation["id"], payload.task)

    LIVE_TURNS[turn["id"]] = LiveTurn(status="queued")
    _scheduler.submit(conversation["id"], turn["id"])

    return ConversationCreateResponse(
        conversation_id=conversation["id"], turn_id=turn["id"]
    )


@router.get("", response_model=ConversationListResponse)
def list_conversations():
    """List past and in-progress GIS workflow chats, most recent first."""

    return ConversationListResponse(conversations=storage.list_conversations())


@router.get("/{conversation_id}", response_model=ConversationDetail)
def get_conversation(conversation_id: str):
    conversation = storage.get_conversation(conversation_id)

    if conversation is None:
        raise HTTPException(404, "Conversation not found.")

    return conversation


@router.delete("/{conversation_id}")
def delete_conversation(conversation_id: str):
    if storage.get_conversation(conversation_id) is None:
        raise HTTPException(404, "Conversation not found.")

    removed_turns = _scheduler.cancel_conversation(conversation_id)
    for tid in removed_turns:
        LIVE_TURNS.pop(tid, None)

    storage.delete_conversation(conversation_id)

    executor_url = os.getenv("SANDBOX_EXECUTOR_URL", "").strip()
    if executor_url:
        from packages.execution.remote_executor import RemoteExecutor

        secret = os.getenv("EXECUTOR_SHARED_SECRET", "").strip()
        RemoteExecutor(executor_url, secret).delete_session(conversation_id)

    return {"deleted": True}


@router.post("/{conversation_id}/turns", response_model=ContinueConversationResponse)
def continue_conversation(conversation_id: str, payload: ContinueConversationRequest):
    """Continue an existing chat with a follow-up task."""

    conversation = storage.get_conversation(conversation_id)

    if conversation is None:
        raise HTTPException(404, "Conversation not found.")

    turn = storage.create_turn(conversation_id, payload.task)

    LIVE_TURNS[turn["id"]] = LiveTurn(status="queued")
    _scheduler.submit(conversation_id, turn["id"])

    return ContinueConversationResponse(turn_id=turn["id"])


@router.get("/{conversation_id}/turns/{turn_id}/stream")
async def stream_turn(conversation_id: str, turn_id: str):
    """
    Server-Sent Events stream of a turn's live reasoning trace.
    """

    live = LIVE_TURNS.get(turn_id)

    if live is None:
        stored = storage.get_turn(turn_id)

        if stored is None or stored["conversation_id"] != conversation_id:
            raise HTTPException(404, "Turn not found.")

        async def replay_generator():
            for event in stored["events"]:
                yield f"data: {json.dumps(event)}\n\n"

            done_event = {
                "node": "server",
                "type": "done",
                "data": {"status": stored["status"], "error": stored["error"]},
            }
            yield f"data: {json.dumps(done_event)}\n\n"

        return StreamingResponse(
            replay_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    async def event_generator():
        sent = 0

        while True:
            with live.lock:
                pending = live.events[sent:]
                status = live.status
                error = live.error
                sent = len(live.events)

            for event in pending:
                yield f"data: {json.dumps(event)}\n\n"

            if status in ("completed", "failed"):
                done_event = {
                    "node": "server",
                    "type": "done",
                    "data": {"status": status, "error": error},
                }
                yield f"data: {json.dumps(done_event)}\n\n"
                LIVE_TURNS.pop(turn_id, None)
                break

            await asyncio.sleep(0.2)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )
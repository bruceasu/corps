import logging
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional

from .executor import NodeExecutor, ToolNodeExecutor
from .model import NodeStatus, RunStatus, WorkflowConfig, WorkflowNode, WorkflowNodeRun, WorkflowRun
from .parser import DAGParser
from .run_store import LocalRunStore

logger = logging.getLogger(__name__)


class WorkflowEngine:
    def __init__(self, execute_tool_func: Callable[..., Any], generate_llm_text_func: Optional[Callable[[str, str, str], str]] = None, run_store: Optional[LocalRunStore] = None):
        self.dag_parser = DAGParser()
        self.execute_tool_func = execute_tool_func
        self.generate_llm_text_func = generate_llm_text_func
        self.run_store = run_store or LocalRunStore()
        self._active_runs: Dict[str, WorkflowRun] = {}
        self.last_run_id: Optional[str] = None

    def execute(self, config: WorkflowConfig, input_data: Dict[str, Any]) -> Dict[str, Any]:
        run = self.start(config, input_data)
        self.last_run_id = run.runId
        self._execute_run(config, run)
        if run.status == RunStatus.FAILED:
            raise RuntimeError(run.error)
        if run.status == RunStatus.CANCELLED:
            raise RuntimeError(run.error or "Workflow cancelled")
        return self._compatibility_context(run)

    def start(self, config: WorkflowConfig, input_data: Dict[str, Any]) -> WorkflowRun:
        sorted_nodes = self.dag_parser.parse(config)
        run = WorkflowRun(input=dict(input_data), nodes={node.id: WorkflowNodeRun(nodeId=node.id, outputKey=node.outputKey or "") for node in sorted_nodes})
        self.run_store.create(run)
        self._active_runs[run.runId] = run
        return run

    def inspect(self, run_id: str) -> WorkflowRun:
        return self.run_store.inspect(run_id)

    def cancel(self, run_id: str) -> WorkflowRun:
        run = self._active_runs.get(run_id) or self.run_store.inspect(run_id)
        run.cancelled = True
        run.status = RunStatus.CANCELLED
        run.error = "Workflow cancelled by caller"
        self._persist(run, "run_cancelled", {"reason": run.error})
        return run

    def resume(self, config: WorkflowConfig, run_id: str) -> Dict[str, Any]:
        sorted_nodes = self.dag_parser.parse(config)
        run = self.run_store.inspect(run_id)
        if run.status in {RunStatus.COMPLETED, RunStatus.CANCELLED}:
            return self._compatibility_context(run)
        node_map = {node.id: node for node in sorted_nodes}
        for node_id, node_run in run.nodes.items():
            if node_run.status == NodeStatus.RUNNING:
                node = node_map[node_id]
                if node.type == "tool" and not node.idempotent:
                    node_run.status = NodeStatus.FAILED
                    node_run.error = "Refusing to replay interrupted non-idempotent tool"
                    node_run.finishedAt = self._now()
                    run.status = RunStatus.FAILED
                    run.error = node_run.error
                    self._persist(run, "node_resume_refused", {"nodeId": node_id, "reason": node_run.error})
                    return self._compatibility_context(run)
                node_run.status = NodeStatus.PENDING
            elif node_run.status in {NodeStatus.FAILED, NodeStatus.TIMED_OUT}:
                node = node_map[node_id]
                if node.type == "agent" or node.idempotent:
                    # An explicit resume starts a fresh, caller-authorized
                    # attempt budget. The append-only event log preserves
                    # previous failures, while non-idempotent tools remain
                    # protected from replay.
                    node_run.status = NodeStatus.PENDING
                    node_run.attempts = 0
        run.status = RunStatus.RUNNING
        run.error = ""
        run.cancelled = False
        self._active_runs[run.runId] = run
        self._persist(run, "run_resumed")
        self._execute_run(config, run)
        return self._compatibility_context(run)

    def _execute_run(self, config: WorkflowConfig, run: WorkflowRun) -> None:
        sorted_nodes = self.dag_parser.parse(config)
        run.status = RunStatus.RUNNING
        self._persist(run, "run_started")
        for node in sorted_nodes:
            node_run = run.nodes[node.id]
            if node_run.status == NodeStatus.SUCCEEDED:
                continue
            if run.cancelled:
                run.status = RunStatus.CANCELLED
                self._persist(run, "run_cancelled", {"reason": run.error or "cancelled"})
                return
            if not self._run_node(node, run):
                return
        run.status = RunStatus.COMPLETED
        self._persist(run, "run_completed")

    def _run_node(self, node: WorkflowNode, run: WorkflowRun) -> bool:
        node_run = run.nodes[node.id]
        max_attempts = node.retryLimit + 1
        while node_run.attempts < max_attempts:
            if run.cancelled:
                run.status = RunStatus.CANCELLED
                self._persist(run, "run_cancelled", {"reason": run.error or "cancelled"})
                return False
            node_run.attempts += 1
            node_run.status = NodeStatus.RUNNING
            node_run.startedAt = self._now()
            node_run.error = ""
            self._persist(run, "node_started", {"nodeId": node.id, "attempt": node_run.attempts})
            try:
                output = self._execute_node(node, self._namespaced_context(run), run)
            except TimeoutError as exc:
                node_run.status = NodeStatus.TIMED_OUT
                node_run.error = str(exc)
            except Exception as exc:
                node_run.status = NodeStatus.FAILED
                node_run.error = str(exc)
            else:
                node_run.output = output
                node_run.status = NodeStatus.SUCCEEDED
                node_run.finishedAt = self._now()
                self._persist(run, "node_succeeded", {"nodeId": node.id, "attempt": node_run.attempts})
                return True
            node_run.finishedAt = self._now()
            self._persist(run, "node_failed", {"nodeId": node.id, "attempt": node_run.attempts, "status": node_run.status.value, "error": node_run.error})
            may_retry = node_run.attempts < max_attempts and (node.type == "agent" or node.idempotent)
            if not may_retry:
                run.status = RunStatus.FAILED
                run.error = f"Node '{node.id}' {node_run.status.value}: {node_run.error}"
                self._persist(run, "run_failed", {"nodeId": node.id, "error": run.error})
                return False
        return False

    def _execute_node(self, node: WorkflowNode, context: Dict[str, Any], run: WorkflowRun) -> Any:
        executor = self._get_executor(node, run)
        def invoke() -> Dict[str, Any]:
            return executor.execute(node, context)
        if node.timeoutSeconds is None:
            output = invoke()
        else:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(invoke)
                try:
                    output = future.result(timeout=float(node.timeoutSeconds))
                except FutureTimeoutError as exc:
                    future.cancel()
                    raise TimeoutError(f"Node '{node.id}' timed out after {node.timeoutSeconds} seconds") from exc
        return output.get(node.outputKey) if node.outputKey and isinstance(output, dict) and node.outputKey in output else output

    def _namespaced_context(self, run: WorkflowRun) -> Dict[str, Any]:
        nodes = {node_id: node_run.output for node_id, node_run in run.nodes.items() if node_run.status == NodeStatus.SUCCEEDED}
        context: Dict[str, Any] = {"input": run.input, "nodes": nodes, "run": {"id": run.runId, "status": run.status.value}}
        for node_id, value in nodes.items():
            context[node_id] = value
            output_key = run.nodes[node_id].outputKey
            if output_key:
                context[output_key] = value
        return context

    def _compatibility_context(self, run: WorkflowRun) -> Dict[str, Any]:
        context = self._namespaced_context(run)
        for node_id, node_run in run.nodes.items():
            if node_run.status != NodeStatus.SUCCEEDED:
                continue
            context[node_id] = node_run.output
        return context

    def _persist(self, run: WorkflowRun, event: str, data: Optional[Dict[str, Any]] = None) -> None:
        self.run_store.append_event(run.runId, event, data)
        self.run_store.save_snapshot(run)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def _get_executor(self, node: WorkflowNode, run: Optional[WorkflowRun] = None) -> NodeExecutor:
        if node.type == "tool":
            return ToolNodeExecutor(lambda name, args: self._invoke_tool(name, args, node, run))
        if node.type == "agent":
            from .executor import AgentNodeExecutor
            return AgentNodeExecutor(self.execute_tool_func, self.generate_llm_text_func)
        raise ValueError(f"Unsupported node type: {node.type}")

    def _invoke_tool(self, name: str, args: Dict[str, Any], node: WorkflowNode, run: Optional[WorkflowRun]) -> Any:
        """Pass policy hints to modern callables while retaining the legacy two-argument API."""
        cancellation = {"is_cancelled": lambda: bool(run and run.cancelled)}
        try:
            return self.execute_tool_func(name, args, timeout_seconds=node.timeoutSeconds, cancellation_token=cancellation)
        except TypeError as exc:
            if "unexpected keyword" not in str(exc):
                raise
            return self.execute_tool_func(name, args)

import re
from collections import deque
from typing import Any, Dict, List, Set

from .model import WorkflowConfig, WorkflowEdge, WorkflowNode

_REFERENCE = re.compile(r"\$\{([^}]+)\}")
_SUPPORTED_NODE_TYPES = {"tool", "agent"}
_RESERVED_OUTPUT_KEYS = {"input", "nodes", "run"}


class DAGParser:
    def validate(self, config: WorkflowConfig) -> None:
        node_ids = [node.id for node in config.nodes]
        if any(not isinstance(node_id, str) or not node_id.strip() for node_id in node_ids):
            raise ValueError("Workflow node ids must be non-empty strings")
        duplicates = sorted({node_id for node_id in node_ids if node_ids.count(node_id) > 1})
        if duplicates:
            raise ValueError(f"Duplicate workflow node ids: {', '.join(duplicates)}")
        node_id_set = set(node_ids)
        output_keys: Set[str] = set()
        for node in config.nodes:
            if node.type not in _SUPPORTED_NODE_TYPES:
                raise ValueError(f"Unsupported node type for '{node.id}': {node.type}")
            if node.type == "tool" and not isinstance(node.toolName, str):
                raise ValueError(f"Tool node '{node.id}' requires toolName")
            if node.outputKey:
                collides_with_node = node.outputKey in node_id_set and node.outputKey != node.id
                if node.outputKey in _RESERVED_OUTPUT_KEYS or node.outputKey in output_keys or collides_with_node:
                    raise ValueError(f"Output key collision: {node.outputKey}")
                output_keys.add(node.outputKey)
            if node.retryLimit < 0:
                raise ValueError(f"Node '{node.id}' retryLimit must be non-negative")
            if node.timeoutSeconds is not None and float(node.timeoutSeconds) <= 0:
                raise ValueError(f"Node '{node.id}' timeoutSeconds must be positive")
        for edge in config.edges:
            if edge.source not in node_id_set or edge.target not in node_id_set:
                raise ValueError(f"Workflow edge has unknown endpoint: {edge.source} -> {edge.target}")
        produced = set(node_ids)
        legacy_output_keys = {node.outputKey for node in config.nodes if node.outputKey}
        for node in config.nodes:
            for reference in self._references(node.arguments):
                root = reference.split(".", 1)[0]
                if root == "nodes":
                    node_id = reference.split(".", 2)[1] if "." in reference else ""
                    if node_id in produced:
                        continue
                if root != "input" and root not in produced and root not in legacy_output_keys:
                    raise ValueError(f"Node '{node.id}' references unknown variable: {reference}")

    def parse(self, config: WorkflowConfig) -> List[WorkflowNode]:
        self.validate(config)
        node_map = {node.id: node for node in config.nodes}
        dependencies: Dict[str, List[str]] = {node.id: [] for node in config.nodes}
        dependents: Dict[str, List[str]] = {node.id: [] for node in config.nodes}
        for edge in config.edges:
            dependencies[edge.target].append(edge.source)
            dependents[edge.source].append(edge.target)
        self._detect_cycle(dependencies, config.nodes)
        return self._topological_sort(node_map, dependencies, dependents)

    def _references(self, value: Any) -> List[str]:
        if isinstance(value, str):
            return _REFERENCE.findall(value)
        if isinstance(value, dict):
            return [ref for item in value.values() for ref in self._references(item)]
        if isinstance(value, list):
            return [ref for item in value for ref in self._references(item)]
        return []

    def _detect_cycle(self, dependencies: Dict[str, List[str]], nodes: List[WorkflowNode]) -> None:
        visited: Set[str] = set()
        rec_stack: Set[str] = set()
        for node in nodes:
            if self._has_cycle_dfs(node.id, dependencies, visited, rec_stack):
                raise ValueError(f"Cycle detected in workflow at node: {node.id}")

    def _has_cycle_dfs(self, node_id: str, dependencies: Dict[str, List[str]], visited: Set[str], rec_stack: Set[str]) -> bool:
        if node_id in rec_stack:
            return True
        if node_id in visited:
            return False
        visited.add(node_id)
        rec_stack.add(node_id)
        for dep in dependencies.get(node_id, []):
            if self._has_cycle_dfs(dep, dependencies, visited, rec_stack):
                return True
        rec_stack.remove(node_id)
        return False

    def _topological_sort(self, node_map: Dict[str, WorkflowNode], dependencies: Dict[str, List[str]], dependents: Dict[str, List[str]]) -> List[WorkflowNode]:
        in_degree = {node_id: len(deps) for node_id, deps in dependencies.items()}
        queue = deque(node_id for node_id, degree in in_degree.items() if degree == 0)
        result: List[WorkflowNode] = []
        while queue:
            node_id = queue.popleft()
            result.append(node_map[node_id])
            for dependent in dependents.get(node_id, []):
                in_degree[dependent] -= 1
                if in_degree[dependent] == 0:
                    queue.append(dependent)
        if len(result) != len(node_map):
            raise ValueError("Circular dependency detected or unreachable nodes in workflow")
        return result


class SkillParser:
    def parse_skill(self, skill_definition: Dict[str, Any]) -> WorkflowConfig:
        nodes: List[WorkflowNode] = []
        edges: List[WorkflowEdge] = []
        previous_step_id = None
        for step in skill_definition.get("steps", []):
            node = WorkflowNode(id=step.get("id"), type=step.get("type", "tool"), toolName=step.get("toolName"), outputKey=step.get("outputKey"), arguments=step.get("arguments", {}), retryLimit=int(step.get("retryLimit", 0)), timeoutSeconds=step.get("timeoutSeconds"), idempotent=bool(step.get("idempotent", False)))
            nodes.append(node)
            if previous_step_id:
                edges.append(WorkflowEdge(source=previous_step_id, target=node.id))
            previous_step_id = node.id
        return WorkflowConfig(nodes=nodes, edges=edges)

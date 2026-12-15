"""
capability_registry.py - Phase 5 SQL Capability Matrix & Evaluation Plan Builder.
Declares explicit SUPPORTED / EXPERIMENTAL / UNSUPPORTED states per dialect and adapter,
validates manifests before execution, and topologically orders test dependencies.
"""

from typing import Any, Dict, List, Set

CAPABILITY_MATRIX: Dict[str, Any] = {
    "dialects": {
        "postgresql": "SUPPORTED",
        "postgres": "SUPPORTED",
        "mysql": "UNSUPPORTED",
        "sqlite": "UNSUPPORTED",
        "mssql": "UNSUPPORTED",
        "oracle": "UNSUPPORTED",
    },
    "adapters": {
        "query_result": {"id": "query_result", "version": "1.0", "status": "SUPPORTED"},
        "db_state": {"id": "db_state", "version": "1.0", "status": "SUPPORTED"},
        "schema_ddl": {"id": "schema_ddl", "version": "1.0", "status": "SUPPORTED"},
        "structural_concept": {"id": "structural_concept", "version": "1.0", "status": "SUPPORTED"},
        "db_objects": {"id": "db_objects", "version": "0.9", "status": "EXPERIMENTAL"},
        "performance": {"id": "performance", "version": "0.9", "status": "EXPERIMENTAL"},
    },
}


def get_capability_matrix() -> Dict[str, Any]:
    """Returns a copy-safe view of the capability registry."""
    return CAPABILITY_MATRIX


def build_evaluation_plan(manifest: Dict[str, Any]) -> Dict[str, Any]:
    """
    Validates manifest dialect, adapter capabilities, criterion links, and test dependencies.
    Returns an ordered execution plan or structured configuration errors before SQL runs.
    """
    errors: List[str] = []
    dialect = str(manifest.get("dialect") or "postgresql").strip().lower()
    dialect_status = CAPABILITY_MATRIX["dialects"].get(dialect, "UNSUPPORTED")
    if dialect_status != "SUPPORTED":
        errors.append(f"UNSUPPORTED_DIALECT: '{dialect}' is {dialect_status}; only PostgreSQL is supported.")

    test_cases = manifest.get("testCases") or []
    adapters_used: List[str] = []
    id_to_idx: Dict[str, int] = {}

    for idx, tc in enumerate(test_cases):
        tc_id = str(tc.get("id") or tc.get("name") or f"tc_{idx}")
        id_to_idx[tc_id] = idx
        adapter_id = str(tc.get("validationType") or "query_result").strip()
        adapter_info = CAPABILITY_MATRIX["adapters"].get(adapter_id)
        if not adapter_info or adapter_info["status"] == "UNSUPPORTED":
            errors.append(f"UNSUPPORTED_CAPABILITY: test '{tc_id}' requests unsupported adapter '{adapter_id}'.")
        elif adapter_id not in adapters_used:
            adapters_used.append(adapter_id)

    # Validate criterion references if manifest declares explicit criteria
    criteria = manifest.get("criteria")
    if isinstance(criteria, list) and criteria:
        valid_criteria: Set[str] = {str(c.get("id") or c.get("criterionId")) for c in criteria if c.get("id") or c.get("criterionId")}
        for idx, tc in enumerate(test_cases):
            cid = tc.get("criterionId")
            if cid and valid_criteria and str(cid) not in valid_criteria:
                errors.append(f"INVALID_CRITERION_REF: test '{tc.get('name', idx)}' references unknown criterionId '{cid}'.")

    # Topological sort on dependsOn
    n = len(test_cases)
    in_degree = [0] * n
    adj: List[List[int]] = [[] for _ in range(n)]
    for idx, tc in enumerate(test_cases):
        deps = tc.get("dependsOn") or []
        for dep in deps:
            dep_idx = id_to_idx.get(str(dep))
            if dep_idx is None:
                errors.append(f"MISSING_DEPENDENCY: test '{tc.get('name', idx)}' depends on unknown test '{dep}'.")
            elif dep_idx == idx:
                errors.append(f"CIRCULAR_DEPENDENCY: test '{tc.get('name', idx)}' depends on itself.")
            else:
                adj[dep_idx].append(idx)
                in_degree[idx] += 1

    queue = [i for i in range(n) if in_degree[i] == 0]
    ordered_indices: List[int] = []
    while queue:
        curr = queue.pop(0)
        ordered_indices.append(curr)
        for nxt in adj[curr]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(ordered_indices) != n:
        errors.append("CIRCULAR_DEPENDENCY: Cycle detected in testCases dependsOn graph.")

    return {
        "valid": len(errors) == 0,
        "dialect": dialect,
        "dialect_status": dialect_status,
        "adapters_used": adapters_used,
        "ordered_test_indices": ordered_indices if len(ordered_indices) == n else list(range(n)),
        "errors": errors,
    }

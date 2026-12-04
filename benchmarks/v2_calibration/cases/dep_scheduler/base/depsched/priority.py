def effective_priorities(
    tasks: dict[str, dict[str, object]],
    dependents: dict[str, set[str]],
) -> dict[str, int]:
    # Buggy: only inspects direct dependents and uses min instead of max transitive propagation.
    result: dict[str, int] = {}
    for tid, spec in tasks.items():
        base_prio = int(spec.get("priority", 0))
        if dependents[tid]:
            child_prio = min(int(tasks[child].get("priority", 0)) for child in dependents[tid])
            result[tid] = min(base_prio, child_prio)
        else:
            result[tid] = base_prio
    return result

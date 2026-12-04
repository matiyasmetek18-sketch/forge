from .graph import validate_dag
from .priority import effective_priorities


def schedule(tasks: dict[str, dict[str, object]], capacity: int) -> list[list[str]]:
    if capacity <= 0:
        raise ValueError("capacity must be positive")
    for tid, spec in tasks.items():
        cost = int(spec.get("cost", 1))
        if cost <= 0:
            raise ValueError(f"invalid cost for {tid}")
        if cost > capacity:
            raise ValueError(f"task {tid} exceeds capacity")

    deps, dependents = validate_dag(tasks)
    prio = effective_priorities(tasks, dependents)
    remaining = set(tasks)
    done: set[str] = set()
    waves: list[list[str]] = []

    while remaining:
        ready = [tid for tid in remaining if deps[tid] <= done]
        # Buggy: tie-breaks by reverse task_id instead of ascending lexicographical order.
        ready.sort(key=lambda tid: (prio[tid], tid), reverse=True)
        wave: list[str] = []
        used = 0
        for tid in ready:
            cost = int(tasks[tid].get("cost", 1))
            if used + cost <= capacity:
                wave.append(tid)
                used += cost
        waves.append(wave)
        for tid in wave:
            remaining.remove(tid)
            done.add(tid)
    return waves

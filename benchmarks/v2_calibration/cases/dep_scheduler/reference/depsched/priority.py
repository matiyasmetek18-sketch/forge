def effective_priorities(
    tasks: dict[str, dict[str, object]],
    dependents: dict[str, set[str]],
) -> dict[str, int]:
    memo: dict[str, int] = {}

    def compute(tid: str) -> int:
        if tid in memo:
            return memo[tid]
        best = int(tasks[tid].get("priority", 0))
        for child in dependents[tid]:
            best = max(best, compute(child))
        memo[tid] = best
        return best

    for tid in tasks:
        compute(tid)
    return memo

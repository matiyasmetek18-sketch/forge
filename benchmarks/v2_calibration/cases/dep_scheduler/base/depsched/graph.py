class CycleError(ValueError):
    pass


def validate_dag(tasks: dict[str, dict[str, object]]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    deps: dict[str, set[str]] = {}
    dependents: dict[str, set[str]] = {tid: set() for tid in tasks}
    for tid, spec in tasks.items():
        task_deps = set(spec.get("deps", ()))
        for dep in task_deps:
            if dep not in tasks:
                raise KeyError(f"unknown dependency: {dep}")
            dependents[dep].add(tid)
        deps[tid] = task_deps

    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done

    def dfs(node: str) -> None:
        st = state.get(node, 0)
        if st == 1:
            raise CycleError(f"cycle involving {node}")
        if st == 2:
            return
        state[node] = 1
        for dep in deps[node]:
            dfs(dep)
        state[node] = 2

    for tid in tasks:
        dfs(tid)
    return deps, dependents

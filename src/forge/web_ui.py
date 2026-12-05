from __future__ import annotations

from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import sqlite3
from urllib.parse import parse_qs, urlparse
import webbrowser

from forge.compare import compare_arms
from forge.html_report import build_dashboard_payload, list_experiments_summary, render_ui_shell
from forge.power import simulate_power
from forge.task import InvalidConfigError


_MAX_LOG_BYTES = 8192


def _is_safe_run_log_dir(path: Path) -> bool:
    return path.parent.name.startswith("forge-run-") and "-logs-" in path.parent.name


def _read_run_logs(db_path: Path, run_id: str) -> dict[str, object]:
    if not run_id:
        raise InvalidConfigError("missing run id")
    with sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT stdout_path, stderr_path FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        raise InvalidConfigError(f"run not found: {run_id}")
    logs: dict[str, str | None] = {}
    stdout_path = Path(row["stdout_path"]) if row["stdout_path"] else None
    stderr_path = Path(row["stderr_path"]) if row["stderr_path"] else None
    candidates: list[tuple[str, Path | None]] = [
        ("agent.stdout", stdout_path if stdout_path and stdout_path.name == "agent.stdout" and _is_safe_run_log_dir(stdout_path) else None),
        ("agent.stderr", stderr_path if stderr_path and stderr_path.name == "agent.stderr" and _is_safe_run_log_dir(stderr_path) else None),
    ]
    if stdout_path is not None and stdout_path.name == "agent.stdout" and _is_safe_run_log_dir(stdout_path):
        log_dir = stdout_path.parent
        for name in ("grader.stdout", "grader.stderr", "regression.stdout", "regression.stderr"):
            candidates.append((name, log_dir / name))
    for label, path in candidates:
        if path is None or path.is_symlink() or not path.is_file():
            logs[label] = None
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            logs[label] = None
            continue
        if len(raw) > _MAX_LOG_BYTES:
            logs[label] = "... [truncated]\n" + raw[-_MAX_LOG_BYTES:].decode("utf-8", errors="replace")
        else:
            logs[label] = raw.decode("utf-8", errors="replace")
    return {"run_id": run_id, "logs": logs}


def dispatch_ui_request(
    request_path: str,
    db_path: Path,
    *,
    default_experiment_id: str | None = None,
    rule_path: Path | None = None,
    bootstrap_samples: int = 1000,
) -> tuple[HTTPStatus, str, bytes]:
    """Route a Forge UI GET request and return (status, content_type, body)."""
    parsed = urlparse(request_path)
    query = parse_qs(parsed.query)
    try:
        if parsed.path == "/":
            experiments = list_experiments_summary(db_path)
            if not experiments:
                html_doc = (
                    "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'/>"
                    "<title>Forge Navigator</title>"
                    "<style>body{margin:0;min-height:100vh;display:grid;place-items:center;"
                    "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;"
                    "background:#070d19;color:#f1f5f9;} .card{max-width:480px;padding:2rem;"
                    "background:#0f172a;border:1px solid #24324a;border-radius:14px;text-align:center;}"
                    "code{background:#182338;padding:0.15rem 0.4rem;border-radius:5px;}</style></head>"
                    "<body><div class='card'><h1>Forge Navigator</h1>"
                    "<p style='color:#94a3b8;'>No experiments are recorded in this database yet.</p>"
                    "<p style='font-size:0.85rem;color:#cbd5e1;'>Run <code>forge run-experiment manifest.toml</code> "
                    "or <code>python3 examples/quickstart/run_quickstart.py</code> first.</p>"
                    "</div></body></html>"
                )
                return HTTPStatus.OK, "text/html; charset=utf-8", html_doc.encode("utf-8")
            exp_id = default_experiment_id or str(experiments[0]["experiment_id"])
            payload = build_dashboard_payload(
                db_path,
                exp_id,
                rule_path,
                bootstrap_samples=bootstrap_samples,
                mode="live",
            )
            return HTTPStatus.OK, "text/html; charset=utf-8", render_ui_shell(payload).encode("utf-8")

        if parsed.path == "/api/experiments":
            body = json.dumps(
                {"experiments": list_experiments_summary(db_path)},
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
            return HTTPStatus.OK, "application/json; charset=utf-8", body

        if parsed.path == "/api/experiment":
            exp_id = (query.get("id") or [default_experiment_id])[0]
            if not exp_id:
                raise InvalidConfigError("missing experiment id")
            baseline = (query.get("baseline") or ["baseline"])[0]
            treatment = (query.get("treatment") or ["skill"])[0]
            payload = build_dashboard_payload(
                db_path,
                exp_id,
                rule_path,
                bootstrap_samples=bootstrap_samples,
                baseline_condition=baseline,
                treatment_condition=treatment,
                mode="live",
            )
            body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
            return HTTPStatus.OK, "application/json; charset=utf-8", body

        if parsed.path == "/api/compare":
            exp_id = (query.get("exp") or [default_experiment_id])[0]
            cond_a = (query.get("a") or [""])[0]
            cond_b = (query.get("b") or [""])[0]
            if not exp_id or not cond_a or not cond_b:
                raise InvalidConfigError("exp, a, and b parameters are required")
            report = compare_arms(
                db_path,
                exp_id,
                cond_a,
                db_path,
                exp_id,
                cond_b,
                bootstrap_samples=min(bootstrap_samples, 1000),
            )
            body = json.dumps(report, separators=(",", ":"), allow_nan=False).encode("utf-8")
            return HTTPStatus.OK, "application/json; charset=utf-8", body

        if parsed.path == "/api/power":
            exp_id = (query.get("exp") or [default_experiment_id])[0]
            tasks = int((query.get("tasks") or ["15"])[0])
            trials = int((query.get("trials") or ["5"])[0])
            effect_pp = float((query.get("effect_pp") or ["15"])[0])
            min_effect_pp = float((query.get("min_effect_pp") or ["3"])[0])
            if tasks > 500 or trials > 100:
                raise InvalidConfigError("tasks must be <= 500 and trials <= 100 in UI mode")
            if not math.isfinite(effect_pp) or not math.isfinite(min_effect_pp):
                raise InvalidConfigError("effect_pp and min_effect_pp must be finite")
            result = simulate_power(
                tasks=tasks,
                trials=trials,
                effect_pp=effect_pp,
                min_effect_pp=min_effect_pp,
                simulations=150,
                bootstrap_samples=150,
                db_path=db_path,
                experiment_id=exp_id,
            )
            body = json.dumps(result, separators=(",", ":"), allow_nan=False).encode("utf-8")
            return HTTPStatus.OK, "application/json; charset=utf-8", body

        if parsed.path == "/api/run-logs":
            run_id = (query.get("id") or [""])[0]
            body = json.dumps(
                _read_run_logs(db_path, run_id),
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
            return HTTPStatus.OK, "application/json; charset=utf-8", body

        err = json.dumps({"error": f"not found: {parsed.path}"}).encode("utf-8")
        return HTTPStatus.NOT_FOUND, "application/json; charset=utf-8", err
    except (InvalidConfigError, ValueError) as exc:
        err = json.dumps({"error": str(exc)}).encode("utf-8")
        return HTTPStatus.BAD_REQUEST, "application/json; charset=utf-8", err


class _ForgeUIHandler(BaseHTTPRequestHandler):
    def __init__(
        self,
        *args,
        db_path: Path,
        default_experiment_id: str | None,
        rule_path: Path | None,
        bootstrap_samples: int,
        **kwargs,
    ) -> None:
        self.db_path = db_path
        self.default_experiment_id = default_experiment_id
        self.rule_path = rule_path
        self.bootstrap_samples = bootstrap_samples
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args) -> None:
        return

    def do_GET(self) -> None:
        status, content_type, body = dispatch_ui_request(
            self.path,
            self.db_path,
            default_experiment_id=self.default_experiment_id,
            rule_path=self.rule_path,
            bootstrap_samples=self.bootstrap_samples,
        )
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def create_ui_server(
    db_path: Path,
    *,
    experiment_id: str | None = None,
    rule_path: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    bootstrap_samples: int = 1000,
) -> ThreadingHTTPServer:
    db_path = db_path.resolve()
    if not db_path.exists():
        raise InvalidConfigError(f"database not found: {db_path}")
    handler = partial(
        _ForgeUIHandler,
        db_path=db_path,
        default_experiment_id=experiment_id,
        rule_path=rule_path,
        bootstrap_samples=bootstrap_samples,
    )
    return ThreadingHTTPServer((host, port), handler)


def serve_ui(
    db_path: Path,
    *,
    experiment_id: str | None = None,
    rule_path: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> None:
    server = create_ui_server(
        db_path,
        experiment_id=experiment_id,
        rule_path=rule_path,
        host=host,
        port=port,
    )
    url = f"http://{host}:{server.server_port}/"
    print(f"Forge UI listening at {url} (Ctrl-C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

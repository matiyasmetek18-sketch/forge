"""Controlled, evidence-driven evaluation runtime for coding-agent procedural skills."""

from __future__ import annotations

__version__ = "2.0.0"

from forge.analysis import AnalysisMismatchError, analyze_experiment, render_report
from forge.analysis_v2 import analyze_experiment_v2, load_rule_v2, render_report_v2
from forge.audit import (
    experiment_status,
    experiment_status_data,
    inspect_runs,
    sanitize_database,
    verify_experiment,
)
from forge.compare import compare_arms, render_comparison
from forge.doctor import doctor_report_data, run_doctor
from forge.experiment import Manifest, load_manifest
from forge.exporter import export_runs
from forge.freeze import record_freeze, require_freeze
from forge.html_report import build_dashboard_payload, render_html_dashboard
from forge.power import render_power_report, simulate_power
from forge.runner import RunOnceRequest, run_once
from forge.scaffolding import lint_skill, lint_skills, lint_task, lint_tasks, scaffold_task
from forge.scheduler import CredentialError, planned_runs, preflight, run_experiment
from forge.task import InvalidConfigError, TaskDefinition, load_task
from forge.trajectory import render_trajectory_report, summarize_trajectories
from forge.validation import validate_task
from forge.web_ui import dispatch_ui_request, serve_ui

__all__ = [
    "__version__",
    "AnalysisMismatchError",
    "CredentialError",
    "InvalidConfigError",
    "Manifest",
    "RunOnceRequest",
    "TaskDefinition",
    "analyze_experiment",
    "analyze_experiment_v2",
    "build_dashboard_payload",
    "compare_arms",
    "dispatch_ui_request",
    "doctor_report_data",
    "experiment_status",
    "experiment_status_data",
    "export_runs",
    "inspect_runs",
    "lint_skill",
    "lint_skills",
    "lint_task",
    "lint_tasks",
    "load_manifest",
    "load_rule_v2",
    "load_task",
    "planned_runs",
    "preflight",
    "record_freeze",
    "render_comparison",
    "render_html_dashboard",
    "render_power_report",
    "render_report",
    "render_report_v2",
    "render_trajectory_report",
    "require_freeze",
    "run_doctor",
    "run_experiment",
    "run_once",
    "sanitize_database",
    "scaffold_task",
    "serve_ui",
    "simulate_power",
    "summarize_trajectories",
    "validate_task",
    "verify_experiment",
]

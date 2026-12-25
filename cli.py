# -*- coding: utf-8 -*-
"""TestMind AI CI/CD 命令行工具：支持测试执行、接口文档导入与多格式报告导出。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from typing import Any

from flask import Flask

import ai_engine
import db
import report_exporter
import spec_importer
import test_runner
from sut_blueprint import sut_bp

_REPORT_FORMATS = ("json", "md", "html", "xlsx")


def create_cli_app() -> Flask:
    """构建无副作用的轻量 CLI Flask 应用（不启动后台调度器，动态遵循 TESTMIND_DB_PATH）。"""
    os.environ["TESTMIND_ENABLE_SCHEDULER"] = "0"
    cli_app = Flask("testmind_cli")
    cli_app.config["TESTING"] = False
    cli_app.register_blueprint(sut_bp)
    db.init_db()
    return cli_app


def _resolve_project(project_ref: str) -> dict[str, Any] | None:
    ref = (project_ref or "").strip()
    if not ref:
        return None
    if ref.isdigit():
        prj = db.get_project(int(ref))
        if prj:
            return prj
    prj = db.get_project_by_code(ref)
    if prj:
        return prj
    for candidate in db.list_projects():
        if str(candidate.get("project_code", "")).lower() == ref.lower():
            return candidate
        if str(candidate.get("name", "")).strip() == ref:
            return candidate
    return None


def _resolve_env(project_id: int, env_ref: str | None) -> tuple[dict[str, Any] | None, str | None]:
    if not env_ref or not str(env_ref).strip():
        return db.get_default_environment(project_id, include_secret=False), None
    ref = str(env_ref).strip()
    envs = db.list_environments(project_id)
    if ref.isdigit():
        eid = int(ref)
        for e in envs:
            if int(e["id"]) == eid:
                return e, None
    for e in envs:
        if str(e.get("name", "")).strip() == ref:
            return e, None
    return None, f"项目 #{project_id} 中未找到环境: {ref}"


def _diagnose_and_save_run_failures(
    project_id: int,
    results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    failed_items = [r for r in results if int(r.get("passed", 0)) == 0 and r.get("id")]
    if not failed_items:
        return []

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    created_or_existing: list[dict[str, Any]] = []
    with db._DB_LOCK:
        with db.get_conn() as conn:
            for item in failed_items:
                existing = conn.execute(
                    "SELECT * FROM defects WHERE result_id = ?", (int(item["id"]),)
                ).fetchone()
                if existing:
                    created_or_existing.append(dict(existing))
                    continue

                diag = ai_engine.diagnose_failure(item, project_id=project_id)
                bug_code = db.next_code("defects", "BUG", conn=conn)
                err_ctx = str(item.get("error_log") or item.get("failure_reason") or "")[:500]
                cur = conn.execute(
                    """
                    INSERT INTO defects (
                        project_id, bug_code, run_id, result_id, case_code, title, severity,
                        bug_type, repro_steps, root_cause, fix_suggestion,
                        fix_code_diff, status, engine_mode, error_context, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)
                    """,
                    (
                        int(project_id),
                        bug_code,
                        item.get("run_id"),
                        item.get("id"),
                        item.get("case_code", ""),
                        diag.get("title", "接口测试失败"),
                        diag.get("severity", "P1"),
                        diag.get("bug_type", "功能缺陷"),
                        diag.get("repro_steps", ""),
                        diag.get("root_cause", ""),
                        diag.get("fix_suggestion", ""),
                        diag.get("fix_code_diff", ""),
                        diag.get("engine_mode", "local"),
                        err_ctx,
                        now,
                        now,
                    ),
                )
                row = conn.execute("SELECT * FROM defects WHERE id = ?", (cur.lastrowid,)).fetchone()
                if row:
                    created_or_existing.append(dict(row))
            conn.commit()
    return created_or_existing


def _render_run_report(
    fmt: str,
    run: dict[str, Any],
    results: list[dict[str, Any]],
    defects: list[dict[str, Any]],
    project: dict[str, Any] | None,
) -> bytes | str:
    norm = (fmt or "json").strip().lower()
    if norm == "json":
        return report_exporter.export_run_json(run, results, defects, project=project)
    if norm == "md":
        return report_exporter.export_run_markdown(run, results, defects, project=project)
    if norm == "html":
        return report_exporter.export_run_html(run, results, defects, project=project)
    if norm == "xlsx":
        return report_exporter.export_run_xlsx(run, results, defects, project=project)
    raise ValueError(f"不支持的报告格式: {fmt}")


def _write_report_output(content: bytes | str, output_path: str | None) -> None:
    if output_path:
        abs_path = os.path.abspath(output_path)
        parent = os.path.dirname(abs_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if isinstance(content, bytes):
            with open(abs_path, "wb") as f:
                f.write(content)
        else:
            with open(abs_path, "w", encoding="utf-8") as f:
                f.write(content)
    else:
        if isinstance(content, bytes):
            raise ValueError("二进制格式（xlsx）必须指定 --output 输出文件路径")
        sys.stdout.write(content)
        if not content.endswith("\n"):
            sys.stdout.write("\n")


def _cmd_run(args: argparse.Namespace) -> int:
    cli_app = create_cli_app()
    project = _resolve_project(args.project)
    if not project:
        sys.stderr.write(f"错误：未找到指定项目 '{args.project}'\n")
        return 2

    pid = int(project["id"])
    env, env_err = _resolve_env(pid, args.env)
    if env_err:
        sys.stderr.write(f"错误：{env_err}\n")
        return 2

    fmt = (args.format or "json").strip().lower()
    if fmt == "xlsx" and not args.output:
        sys.stderr.write("错误：导出 xlsx 报告时必须提供 --output <path>\n")
        return 2

    outcome = test_runner.execute_suite(
        cli_app,
        project_id=pid,
        env_id=int(env["id"]) if env and env.get("id") is not None else None,
        module=args.module or "全部模块",
        concurrency=max(1, min(10, int(args.concurrency or 1))),
        trigger_type="cli",
        triggered_by="cli",
        async_mode=False,
    )

    if "error" in outcome:
        db.write_audit_log(
            "cli.run",
            username="cli",
            role="cli",
            project_id=pid,
            resource_type="test_run",
            detail_json={"error": outcome["error"], "module": args.module},
            status_code=400,
        )
        sys.stderr.write(f"错误：{outcome['error']}\n")
        return 2

    run = outcome["run"]
    results = outcome["results"]

    if args.diagnose:
        _diagnose_and_save_run_failures(pid, results)

    run_defects = [
        d for d in db.list_defects(project_id=pid)
        if d.get("run_id") == run.get("id")
    ]

    rendered = _render_run_report(fmt, run, results, run_defects, project)
    _write_report_output(rendered, args.output)
    if args.output:
        summary = {
            "run_id": run.get("id"),
            "run_code": run.get("run_code"),
            "project_id": pid,
            "total": run.get("total"),
            "passed": run.get("passed"),
            "failed": run.get("failed"),
            "pass_rate": run.get("pass_rate"),
            "output": os.path.abspath(args.output),
        }
        sys.stdout.write(json.dumps(summary, ensure_ascii=False) + "\n")

    db.write_audit_log(
        "cli.run",
        username="cli",
        role="cli",
        project_id=pid,
        resource_type="test_run",
        resource_id=str(run.get("id", "")),
        detail_json={
            "run_code": run.get("run_code"),
            "module": run.get("module"),
            "env_name": run.get("env_name"),
            "total": run.get("total"),
            "passed": run.get("passed"),
            "failed": run.get("failed"),
            "format": fmt,
        },
        status_code=200,
    )

    if args.fail_on_error and int(run.get("failed", 0) or 0) > 0:
        return 1
    return 0


def _cmd_import_spec(args: argparse.Namespace) -> int:
    create_cli_app()
    project = _resolve_project(args.project)
    if not project:
        sys.stderr.write(f"错误：未找到指定项目 '{args.project}'\n")
        return 2

    pid = int(project["id"])
    file_path = os.path.abspath(args.file)
    if not os.path.isfile(file_path):
        sys.stderr.write(f"错误：接口文档文件不存在 '{args.file}'\n")
        return 2

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
        parsed = spec_importer.parse_spec_content(
            content,
            fmt=args.format or "auto",
            generate_negative_cases=bool(args.negative_cases),
        )
    except Exception as exc:
        sys.stderr.write(f"错误：接口文档解析失败 - {exc}\n")
        return 2

    saved = db.save_cases_batch(parsed["cases"], project_id=pid)
    summary = {
        "project_id": pid,
        "project_code": project.get("project_code"),
        "spec_type": parsed.get("spec_type"),
        "title": parsed.get("title"),
        "base_url": parsed.get("base_url"),
        "saved_count": len(saved),
        "case_codes": [c.get("case_code") for c in saved],
    }

    db.write_audit_log(
        "cli.import_spec",
        username="cli",
        role="cli",
        project_id=pid,
        resource_type="test_case",
        resource_id=str(len(saved)),
        detail_json={
            "file": os.path.basename(file_path),
            "spec_type": parsed.get("spec_type"),
            "saved_count": len(saved),
        },
        status_code=200,
    )

    sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    return 0


def _cmd_export_report(args: argparse.Namespace) -> int:
    create_cli_app()
    run = db.get_run(int(args.run_id))
    if not run:
        sys.stderr.write(f"错误：执行记录不存在（run_id={args.run_id}）\n")
        return 2

    fmt = (args.format or "html").strip().lower()
    if fmt == "xlsx" and not args.output:
        sys.stderr.write("错误：导出 xlsx 报告时必须提供 --output <path>\n")
        return 2

    pid = int(run.get("project_id") or 1)
    results = db.list_run_results(int(run["id"]))
    defects = [
        d for d in db.list_defects(project_id=pid)
        if d.get("run_id") == run.get("id")
    ]
    project = db.get_project(pid)

    rendered = _render_run_report(fmt, run, results, defects, project)
    _write_report_output(rendered, args.output)
    if args.output:
        sys.stdout.write(
            json.dumps(
                {
                    "run_id": run.get("id"),
                    "run_code": run.get("run_code"),
                    "format": fmt,
                    "output": os.path.abspath(args.output),
                },
                ensure_ascii=False,
            )
            + "\n"
        )

    db.write_audit_log(
        "cli.export_report",
        username="cli",
        role="cli",
        project_id=pid,
        resource_type="test_run",
        resource_id=str(run.get("id")),
        detail_json={"format": fmt, "output": args.output or "stdout"},
        status_code=200,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="testmind-cli",
        description="TestMind AI CI/CD 命令行工具",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="执行指定项目测试套件并输出报告")
    p_run.add_argument("--project", required=True, help="项目 ID、项目编码(PRJ-001)或项目名称")
    p_run.add_argument("--env", default=None, help="环境 ID 或环境名称（默认使用项目默认环境）")
    p_run.add_argument("--module", default="全部模块", help="按模块过滤（默认全部模块）")
    p_run.add_argument("--concurrency", type=int, default=1, help="并发数 1..10（默认 1）")
    p_run.add_argument("--format", choices=_REPORT_FORMATS, default="json", help="报告输出格式")
    p_run.add_argument("--output", default=None, help="报告输出文件路径")
    p_run.add_argument("--fail-on-error", action="store_true", help="存在失败用例时返回退出码 1")
    p_run.add_argument("--diagnose", action="store_true", help="自动对失败用例执行 AI 缺陷诊断")
    p_run.set_defaults(func=_cmd_run)

    p_imp = sub.add_parser("import-spec", help="导入 OpenAPI / Swagger / Postman 文档生成用例")
    p_imp.add_argument("--project", required=True, help="项目 ID、项目编码或项目名称")
    p_imp.add_argument("--file", required=True, help="接口文档文件路径")
    p_imp.add_argument(
        "--format",
        choices=("auto", "openapi", "swagger", "postman"),
        default="auto",
        help="文档格式（默认 auto）",
    )
    p_imp.add_argument("--negative-cases", action="store_true", help="是否同时生成异常流/边界测试用例")
    p_imp.set_defaults(func=_cmd_import_spec)

    p_exp = sub.add_parser("export-report", help="导出指定执行批次测试报告")
    p_exp.add_argument("--run-id", type=int, required=True, help="执行批次 ID")
    p_exp.add_argument("--format", choices=_REPORT_FORMATS, default="html", help="导出格式")
    p_exp.add_argument("--output", default=None, help="输出文件路径（xlsx 必填）")
    p_exp.set_defaults(func=_cmd_export_report)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        return int(args.func(args))
    except Exception as exc:
        sys.stderr.write(f"错误：{exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

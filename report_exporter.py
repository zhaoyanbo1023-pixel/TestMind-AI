# -*- coding: utf-8 -*-
"""多格式导出模块：支持用例与运行报告的 Excel (.xlsx)、Markdown (.md)、JSON (.json) 与 HTML 导出。"""

from __future__ import annotations

import html
import io
import json
from datetime import datetime
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side


def _parse_json_safe(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


def _format_assertions_summary(raw_assertions: Any) -> str:
    items = _parse_json_safe(raw_assertions, [])
    if not isinstance(items, list) or not items:
        return ""
    parts: list[str] = []
    for a in items:
        if not isinstance(a, dict):
            continue
        passed = a.get("passed")
        mark = "PASS" if passed is True else ("FAIL" if passed is False else "RULE")
        atype = a.get("type", "assert")
        target = a.get("path") or a.get("name") or ""
        op = a.get("op", "")
        exp = a.get("expected") if "expected" in a else a.get("required_fields", "")
        act = a.get("actual", "")
        msg = a.get("message", "")
        if msg:
            parts.append(f"[{mark}] {msg}")
        else:
            parts.append(f"[{mark}] {atype} {target} {op} 预期={exp} 实际={act}".strip())
    return " | ".join(parts)


# ---------------------------------------------------------------------------
# 用例导出 (.xlsx / .md)
# ---------------------------------------------------------------------------


def export_cases_xlsx(cases: list[dict[str, Any]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "TestMind_测试用例"

    headers = [
        ("用例编号", 12),
        ("所属模块", 14),
        ("用例标题", 36),
        ("测试方法", 14),
        ("优先级", 10),
        ("请求方法", 10),
        ("接口路径", 28),
        ("请求参数(JSON)", 34),
        ("预期状态码", 12),
        ("测试步骤", 38),
        ("预期结果", 30),
        ("请求头(JSON)", 26),
        ("断言规则(JSON)", 32),
        ("变量提取(JSON)", 26),
    ]

    header_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    header_font = Font(name="Microsoft YaHei", size=11, bold=True, color="FFFFFF")
    body_font = Font(name="Microsoft YaHei", size=10, color="1E293B")
    thin_side = Side(style="thin", color="CBD5E1")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    priority_fills = {
        "P0": PatternFill(start_color="FFE4E6", end_color="FFE4E6", fill_type="solid"),
        "P1": PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid"),
        "P2": PatternFill(start_color="E0F2FE", end_color="E0F2FE", fill_type="solid"),
    }

    for col_idx, (title, width) in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx, value=title)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border
        col_letter = ws.cell(row=1, column=col_idx).column_letter
        ws.column_dimensions[col_letter].width = width
    ws.row_dimensions[1].height = 28

    for row_idx, c in enumerate(cases, start=2):
        values = [
            c.get("case_code", ""),
            c.get("module", ""),
            c.get("title", ""),
            c.get("category", ""),
            c.get("priority", "P1"),
            c.get("method", "POST"),
            c.get("endpoint", ""),
            c.get("payload_json", "{}"),
            c.get("expected_status", 200),
            c.get("steps", ""),
            c.get("expected_result", ""),
            c.get("headers_json", "{}"),
            c.get("assertions_json", "[]"),
            c.get("extract_rules_json", "[]"),
        ]
        for col_idx, val in enumerate(values, start=1):
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.font = body_font
            cell.border = border
            cell.alignment = Alignment(
                horizontal="center" if col_idx in (1, 4, 5, 6, 9) else "left",
                vertical="center",
                wrap_text=True,
            )
            if col_idx == 5 and val in priority_fills:
                cell.fill = priority_fills[val]
        ws.row_dimensions[row_idx].height = 34

    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_cases_markdown(cases: list[dict[str, Any]]) -> str:
    lines = [
        "# TestMind AI 测试用例清单",
        "",
        "| 编号 | 模块 | 标题 | 测试方法 | 优先级 | 接口 | 预期状态码 | 预期结果 |",
        "|---|---|---|---|---|---|---:|---|",
    ]
    for c in cases:
        ep = f"`{c.get('method', 'POST')} {c.get('endpoint', '')}`"
        lines.append(
            f"| {c.get('case_code','')} | {c.get('module','')} | {c.get('title','')} | "
            f"{c.get('category','')} | {c.get('priority','')} | {ep} | "
            f"{c.get('expected_status', 200)} | {c.get('expected_result','')} |"
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 运行报告导出 (.html / .json / .md / .xlsx)
# ---------------------------------------------------------------------------


def export_run_html(
    run: dict[str, Any],
    results: list[dict[str, Any]],
    defects: list[dict[str, Any]],
    project: dict[str, Any] | None = None,
) -> str:
    esc = html.escape
    pass_rate = float(run.get("pass_rate", 0))
    rate_color = "#10B981" if pass_rate >= 95 else ("#D97706" if pass_rate >= 70 else "#E11D48")

    project_label = ""
    if project:
        pcode = project.get("project_code", "")
        pname = project.get("name", "")
        project_label = f"{pcode} {pname}".strip()
    elif run.get("project_id") is not None:
        project_label = f"项目 #{run.get('project_id')}"

    env_label = str(run.get("env_name") or run.get("sut_version") or "默认环境")
    trigger_label = str(run.get("trigger_type") or "manual")
    concurrency_label = str(run.get("concurrency") or 1)

    meta_parts = [
        f"执行批次：{esc(str(run.get('run_code', '')))}",
        f"所属项目：{esc(project_label)}" if project_label else "",
        f"执行环境：{esc(env_label)}（靶场 {esc(str(run.get('sut_version', '')))}）",
        f"模块：{esc(str(run.get('module', '')))}",
        f"触发方式：{esc(trigger_label)}（并发={esc(concurrency_label)}）",
        f"时间：{esc(str(run.get('created_at', '')))}",
    ]
    meta_text = " ｜ ".join(p for p in meta_parts if p)

    rows_html = []
    for r in results:
        ok = int(r.get("passed", 0)) == 1
        badge = '<span class="badge pass">通过 PASS</span>' if ok else '<span class="badge fail">失败 FAIL</span>'
        reason = r.get("failure_reason", "") or "全部断言通过"
        assertion_summary = _format_assertions_summary(r.get("assertion_details_json"))
        err_log = str(r.get("error_log", "") or "").strip()

        detail_blocks = [esc(str(reason))]
        if assertion_summary:
            detail_blocks.append(f'<div class="sub-note">断言明细：{esc(assertion_summary)}</div>')
        if err_log:
            detail_blocks.append(f'<div class="sub-err">错误日志：{esc(err_log[:400])}</div>')

        rows_html.append(
            f"""
            <tr>
              <td><strong>{esc(str(r.get('case_code','')))}</strong></td>
              <td>{esc(str(r.get('case_title','')))}</td>
              <td>{esc(str(r.get('category','')))}</td>
              <td><code>{esc(str(r.get('method','')))} {esc(str(r.get('endpoint','')))}</code></td>
              <td>{esc(str(r.get('expected_status','')))} / <strong>{esc(str(r.get('actual_status','')))}</strong></td>
              <td>{r.get('latency_ms', 0)} ms</td>
              <td>{badge}</td>
              <td class="reason">{''.join(detail_blocks)}</td>
            </tr>
            """
        )

    defects_html = []
    for d in defects:
        sev = esc(str(d.get("severity", "P1")))
        err_ctx = str(d.get("error_context", "") or "").strip()
        ctx_html = f"<p><strong>错误上下文：</strong>{esc(err_ctx)}</p>" if err_ctx else ""
        defects_html.append(
            f"""
            <div class="defect-card">
              <div class="defect-head">
                <span class="sev sev-{sev.lower()}">{sev}</span>
                <strong>{esc(str(d.get('bug_code','')))} · {esc(str(d.get('title','')))}</strong>
                <span class="tag">{esc(str(d.get('bug_type','')))}</span>
                <span class="tag">{esc(str(d.get('status','open')))}</span>
              </div>
              <p><strong>根因剖析：</strong>{esc(str(d.get('root_cause','')))}</p>
              <p><strong>修复建议：</strong>{esc(str(d.get('fix_suggestion','')))}</p>
              {ctx_html}
              <pre>{esc(str(d.get('fix_code_diff','')))}</pre>
            </div>
            """
        )

    defects_section = (
        "\n".join(defects_html)
        if defects_html
        else '<div class="empty-ok">本次测试执行未发现未解决缺陷，系统质量健康！</div>'
    )

    run_err = str(run.get("error_message", "") or "").strip()
    run_err_html = f'<div class="run-warn">执行提示：{esc(run_err)}</div>' if run_err else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<title>TestMind AI 测试报告 - {esc(str(run.get('run_code','')))}</title>
<style>
  body {{ font-family: "Microsoft YaHei", "Segoe UI", sans-serif; background: #F8FAFC; color: #1E293B; margin: 0; padding: 32px; }}
  .wrap {{ max-width: 1180px; margin: 0 auto; background: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 14px; padding: 32px; }}
  .header {{ display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 1px solid #E2E8F0; padding-bottom: 20px; margin-bottom: 24px; }}
  h1 {{ margin: 0 0 6px; font-size: 24px; color: #0F172A; }}
  .meta {{ color: #64748B; font-size: 13px; line-height: 1.6; }}
  .kpis {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; margin-bottom: 24px; }}
  .kpi {{ background: #F8FAFC; border: 1px solid #E2E8F0; border-radius: 10px; padding: 16px; }}
  .kpi .label {{ font-size: 12px; color: #64748B; }}
  .kpi .val {{ font-size: 28px; font-weight: 700; margin-top: 6px; }}
  .bar-bg {{ height: 10px; background: #E2E8F0; border-radius: 999px; overflow: hidden; margin-bottom: 28px; }}
  .bar-fg {{ height: 100%; background: {rate_color}; width: {pass_rate}%; }}
  .run-warn {{ padding: 10px 14px; background: #FEF3C7; color: #92400E; border: 1px solid #FDE68A; border-radius: 8px; font-size: 13px; margin-bottom: 16px; }}
  h2 {{ font-size: 18px; margin: 28px 0 12px; color: #0F172A; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ border-bottom: 1px solid #E2E8F0; padding: 10px 8px; text-align: left; vertical-align: top; }}
  th {{ background: #F1F5F9; color: #334155; font-weight: 600; }}
  .badge {{ display: inline-block; padding: 3px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; }}
  .badge.pass {{ background: #D1FAE5; color: #065F46; }}
  .badge.fail {{ background: #FFE4E6; color: #9F1239; }}
  .sub-note {{ margin-top: 4px; font-size: 12px; color: #475569; }}
  .sub-err {{ margin-top: 4px; font-size: 12px; color: #BE123C; font-family: monospace; }}
  .defect-card {{ border: 1px solid #E2E8F0; border-radius: 10px; padding: 16px; margin-bottom: 14px; background: #FFFFFF; }}
  .defect-head {{ display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 10px; }}
  .sev {{ padding: 2px 8px; border-radius: 6px; font-size: 12px; font-weight: 700; }}
  .sev-p0 {{ background: #FFE4E6; color: #BE123C; }}
  .sev-p1 {{ background: #FEF3C7; color: #B45309; }}
  .sev-p2 {{ background: #E0F2FE; color: #0369A1; }}
  .tag {{ background: #EEF2FF; color: #4338CA; padding: 2px 8px; border-radius: 6px; font-size: 12px; }}
  pre {{ background: #0F172A; color: #E2E8F0; padding: 12px; border-radius: 8px; overflow-x: auto; font-size: 12px; line-height: 1.5; }}
  .empty-ok {{ padding: 20px; background: #ECFDF5; color: #065F46; border: 1px solid #A7F3D0; border-radius: 10px; font-weight: 600; }}
  @media print {{ body {{ padding: 0; background: #FFFFFF; }} .wrap {{ border: none; }} }}
</style>
</head>
<body>
  <div class="wrap">
    <div class="header">
      <div>
        <h1>TestMind AI 自动化测试质量报告</h1>
        <div class="meta">{meta_text}</div>
      </div>
      <div style="text-align:right">
        <div style="font-size:12px;color:#64748B;">综合通过率</div>
        <div style="font-size:32px;font-weight:800;color:{rate_color};">{pass_rate}%</div>
      </div>
    </div>

    {run_err_html}

    <div class="kpis">
      <div class="kpi"><div class="label">执行用例总数</div><div class="val">{run.get('total', 0)}</div></div>
      <div class="kpi"><div class="label">通过用例数</div><div class="val" style="color:#10B981;">{run.get('passed', 0)}</div></div>
      <div class="kpi"><div class="label">失败用例数</div><div class="val" style="color:#E11D48;">{run.get('failed', 0)}</div></div>
      <div class="kpi"><div class="label">总耗时</div><div class="val" style="color:#4F46E5;">{run.get('duration_ms', 0)} ms</div></div>
    </div>

    <div class="bar-bg"><div class="bar-fg"></div></div>

    <h2>一、自动化测试执行明细</h2>
    <table>
      <thead>
        <tr><th>编号</th><th>用例标题</th><th>方法</th><th>接口</th><th>预期/实际</th><th>耗时</th><th>结果</th><th>断言说明</th></tr>
      </thead>
      <tbody>
        {''.join(rows_html)}
      </tbody>
    </table>

    <h2>二、AI 缺陷根因诊断汇总</h2>
    {defects_section}
  </div>
</body>
</html>
"""


def generate_html_report(
    run_summary: dict[str, Any],
    results: list[dict[str, Any]],
    defects: list[dict[str, Any]],
    project: dict[str, Any] | None = None,
) -> str:
    """兼容旧版调用名，委托 export_run_html 生成独立 HTML 测试报告。"""
    return export_run_html(run_summary, results, defects, project=project)


def export_run_json(
    run: dict[str, Any],
    results: list[dict[str, Any]],
    defects: list[dict[str, Any]],
    project: dict[str, Any] | None = None,
) -> str:
    sev_dist = {"P0": 0, "P1": 0, "P2": 0}
    for d in defects:
        sev = str(d.get("severity", "P1"))
        sev_dist[sev] = sev_dist.get(sev, 0) + 1

    enriched_results = []
    for r in results:
        item = dict(r)
        item["request_headers"] = _parse_json_safe(r.get("request_headers_json"), {})
        item["response_headers"] = _parse_json_safe(r.get("response_headers_json"), {})
        item["extracted_vars"] = _parse_json_safe(r.get("extracted_vars_json"), {})
        item["assertion_details"] = _parse_json_safe(r.get("assertion_details_json"), [])
        enriched_results.append(item)

    payload = {
        "report_title": "TestMind AI 自动化测试质量报告",
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "project": project or {"id": run.get("project_id")},
        "run": dict(run),
        "summary": {
            "total": int(run.get("total", len(results)) or 0),
            "passed": int(run.get("passed", 0) or 0),
            "failed": int(run.get("failed", 0) or 0),
            "pass_rate": float(run.get("pass_rate", 0.0) or 0.0),
            "duration_ms": float(run.get("duration_ms", 0.0) or 0.0),
            "defect_count": len(defects),
            "open_defects": sum(1 for d in defects if d.get("status", "open") == "open"),
            "severity_distribution": sev_dist,
        },
        "results": enriched_results,
        "defects": [dict(d) for d in defects],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def export_run_markdown(
    run: dict[str, Any],
    results: list[dict[str, Any]],
    defects: list[dict[str, Any]],
    project: dict[str, Any] | None = None,
) -> str:
    project_name = (
        f"{project.get('project_code', '')} {project.get('name', '')}".strip()
        if project
        else f"项目 #{run.get('project_id', 1)}"
    )
    env_name = run.get("env_name") or run.get("sut_version") or "默认环境"

    lines = [
        "# TestMind AI 自动化测试质量报告",
        "",
        "## 一、执行概览",
        "",
        f"- **所属项目**：{project_name}",
        f"- **执行批次**：`{run.get('run_code', '')}`",
        f"- **执行环境**：{env_name}（靶场版本：`{run.get('sut_version', '')}`）",
        f"- **测试模块**：{run.get('module', '全部模块')}",
        f"- **触发方式**：{run.get('trigger_type', 'manual')}（触发人：{run.get('triggered_by', '') or 'system'}，并发数：{run.get('concurrency', 1)}）",
        f"- **执行状态**：{run.get('status', 'completed')}",
        f"- **执行时间**：{run.get('created_at', '')}",
        f"- **汇总指标**：总数 **{run.get('total', 0)}** ｜ 通过 **{run.get('passed', 0)}** ｜ 失败 **{run.get('failed', 0)}** ｜ 通过率 **{run.get('pass_rate', 0)}%** ｜ 总耗时 **{run.get('duration_ms', 0)} ms**",
    ]
    if run.get("error_message"):
        lines.append(f"- **执行备注**：{run.get('error_message')}")

    lines.extend([
        "",
        "## 二、自动化测试执行明细",
        "",
        "| 编号 | 标题 | 测试方法 | 接口 | 预期/实际状态 | 耗时(ms) | 结果 | 断言与失败说明 |",
        "|---|---|---|---|---|---:|---|---|",
    ])
    for r in results:
        ok = int(r.get("passed", 0)) == 1
        status_label = "PASS" if ok else "FAIL"
        ep = f"`{r.get('method', '')} {r.get('endpoint', '')}`"
        reason = str(r.get("failure_reason", "") or "全部断言通过").replace("|", "\\|").replace("\n", " ")
        assert_sum = _format_assertions_summary(r.get("assertion_details_json")).replace("|", "\\|").replace("\n", " ")
        note = reason if not assert_sum else f"{reason}（{assert_sum}）"
        lines.append(
            f"| {r.get('case_code', '')} | {str(r.get('case_title', '')).replace('|', '\\|')} | "
            f"{r.get('category', '')} | {ep} | {r.get('expected_status', '')}/{r.get('actual_status', '')} | "
            f"{r.get('latency_ms', 0)} | {status_label} | {note} |"
        )

    lines.extend(["", "## 三、AI 缺陷根因诊断汇总", ""])
    if not defects:
        lines.append("> 本次测试执行未发现未解决缺陷，系统质量健康！")
    else:
        for d in defects:
            lines.extend([
                f"### {d.get('bug_code', '')} · [{d.get('severity', 'P1')}] {d.get('title', '')}",
                "",
                f"- **缺陷类型**：{d.get('bug_type', '')}",
                f"- **关联用例**：{d.get('case_code', '')}",
                f"- **当前状态**：{d.get('status', 'open')}（诊断引擎：{d.get('engine_mode', 'local')}）",
                f"- **根因剖析**：{d.get('root_cause', '')}",
                f"- **修复建议**：{d.get('fix_suggestion', '')}",
            ])
            if d.get("error_context"):
                lines.append(f"- **错误上下文**：{d.get('error_context')}")
            if d.get("fix_code_diff"):
                lines.extend(["", "```diff", str(d.get("fix_code_diff", "")), "```"])
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def export_run_xlsx(
    run: dict[str, Any],
    results: list[dict[str, Any]],
    defects: list[dict[str, Any]],
    project: dict[str, Any] | None = None,
) -> bytes:
    wb = Workbook()

    header_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    header_font = Font(name="Microsoft YaHei", size=11, bold=True, color="FFFFFF")
    body_font = Font(name="Microsoft YaHei", size=10, color="1E293B")
    label_font = Font(name="Microsoft YaHei", size=10, bold=True, color="0F172A")
    label_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    thin_side = Side(style="thin", color="CBD5E1")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    pass_fill = PatternFill(start_color="D1FAE5", end_color="D1FAE5", fill_type="solid")
    fail_fill = PatternFill(start_color="FFE4E6", end_color="FFE4E6", fill_type="solid")
    sev_fills = {
        "P0": PatternFill(start_color="FFE4E6", end_color="FFE4E6", fill_type="solid"),
        "P1": PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid"),
        "P2": PatternFill(start_color="E0F2FE", end_color="E0F2FE", fill_type="solid"),
    }

    # Sheet 1: 执行概览
    ws_overview = wb.active
    ws_overview.title = "执行概览"
    project_label = (
        f"{project.get('project_code', '')} {project.get('name', '')}".strip()
        if project
        else f"项目 #{run.get('project_id', 1)}"
    )
    overview_rows = [
        ("报告标题", "TestMind AI 自动化测试质量报告"),
        ("所属项目", project_label),
        ("执行批次", run.get("run_code", "")),
        ("执行环境", run.get("env_name") or run.get("sut_version") or "默认环境"),
        ("靶场版本", run.get("sut_version", "")),
        ("测试模块", run.get("module", "全部模块")),
        ("执行状态", run.get("status", "completed")),
        ("触发方式", run.get("trigger_type", "manual")),
        ("触发人", run.get("triggered_by", "") or "system"),
        ("并发数", run.get("concurrency", 1)),
        ("执行用例总数", run.get("total", 0)),
        ("通过用例数", run.get("passed", 0)),
        ("失败用例数", run.get("failed", 0)),
        ("综合通过率", f"{run.get('pass_rate', 0)}%"),
        ("总耗时 (ms)", run.get("duration_ms", 0)),
        ("缺陷总数", len(defects)),
        ("开始时间", run.get("created_at", "")),
        ("完成时间", run.get("finished_at", "")),
        ("备注信息", run.get("error_message", "")),
    ]
    ws_overview.cell(row=1, column=1, value="指标项").fill = header_fill
    ws_overview.cell(row=1, column=1).font = header_font
    ws_overview.cell(row=1, column=1).alignment = Alignment(horizontal="center", vertical="center")
    ws_overview.cell(row=1, column=1).border = border
    ws_overview.cell(row=1, column=2, value="详情").fill = header_fill
    ws_overview.cell(row=1, column=2).font = header_font
    ws_overview.cell(row=1, column=2).alignment = Alignment(horizontal="center", vertical="center")
    ws_overview.cell(row=1, column=2).border = border
    ws_overview.row_dimensions[1].height = 26

    for idx, (k, v) in enumerate(overview_rows, start=2):
        c1 = ws_overview.cell(row=idx, column=1, value=k)
        c2 = ws_overview.cell(row=idx, column=2, value=v)
        c1.font = label_font
        c1.fill = label_fill
        c1.border = border
        c1.alignment = Alignment(horizontal="left", vertical="center")
        c2.font = body_font
        c2.border = border
        c2.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        ws_overview.row_dimensions[idx].height = 24
    ws_overview.column_dimensions["A"].width = 24
    ws_overview.column_dimensions["B"].width = 60
    ws_overview.freeze_panes = "A2"

    # Sheet 2: 执行明细
    ws_results = wb.create_sheet(title="执行明细")
    res_headers = [
        ("用例编号", 12),
        ("用例标题", 34),
        ("测试方法", 14),
        ("优先级", 10),
        ("请求方法", 10),
        ("接口路径", 28),
        ("预期状态码", 12),
        ("实际状态码", 12),
        ("耗时(ms)", 12),
        ("执行结果", 12),
        ("失败原因", 36),
        ("断言明细", 38),
        ("提取变量", 24),
        ("错误日志", 34),
    ]
    for col_idx, (title, width) in enumerate(res_headers, start=1):
        cell = ws_results.cell(row=1, column=col_idx, value=title)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border
        ws_results.column_dimensions[cell.column_letter].width = width
    ws_results.row_dimensions[1].height = 26

    for row_idx, r in enumerate(results, start=2):
        ok = int(r.get("passed", 0)) == 1
        values = [
            r.get("case_code", ""),
            r.get("case_title", ""),
            r.get("category", ""),
            r.get("priority", ""),
            r.get("method", ""),
            r.get("endpoint", ""),
            r.get("expected_status", 200),
            r.get("actual_status", 0),
            r.get("latency_ms", 0),
            "PASS" if ok else "FAIL",
            r.get("failure_reason", "") or "全部断言通过",
            _format_assertions_summary(r.get("assertion_details_json")),
            r.get("extracted_vars_json", "{}"),
            r.get("error_log", ""),
        ]
        for col_idx, val in enumerate(values, start=1):
            cell = ws_results.cell(row=row_idx, column=col_idx, value=val)
            cell.font = body_font
            cell.border = border
            cell.alignment = Alignment(
                horizontal="center" if col_idx in (1, 3, 4, 5, 7, 8, 9, 10) else "left",
                vertical="center",
                wrap_text=True,
            )
            if col_idx == 10:
                cell.fill = pass_fill if ok else fail_fill
        ws_results.row_dimensions[row_idx].height = 30
    ws_results.freeze_panes = "A2"

    # Sheet 3: 缺陷诊断
    ws_defects = wb.create_sheet(title="缺陷诊断")
    def_headers = [
        ("缺陷编号", 12),
        ("关联用例", 12),
        ("严重程度", 10),
        ("缺陷类型", 22),
        ("状态", 12),
        ("缺陷标题", 36),
        ("复现步骤", 38),
        ("根因剖析", 44),
        ("修复建议", 40),
        ("修复代码 Diff", 42),
        ("诊断引擎", 12),
        ("错误上下文", 30),
    ]
    for col_idx, (title, width) in enumerate(def_headers, start=1):
        cell = ws_defects.cell(row=1, column=col_idx, value=title)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border
        ws_defects.column_dimensions[cell.column_letter].width = width
    ws_defects.row_dimensions[1].height = 26

    for row_idx, d in enumerate(defects, start=2):
        sev = str(d.get("severity", "P1"))
        values = [
            d.get("bug_code", ""),
            d.get("case_code", ""),
            sev,
            d.get("bug_type", ""),
            d.get("status", "open"),
            d.get("title", ""),
            d.get("repro_steps", ""),
            d.get("root_cause", ""),
            d.get("fix_suggestion", ""),
            d.get("fix_code_diff", ""),
            d.get("engine_mode", "local"),
            d.get("error_context", ""),
        ]
        for col_idx, val in enumerate(values, start=1):
            cell = ws_defects.cell(row=row_idx, column=col_idx, value=val)
            cell.font = body_font
            cell.border = border
            cell.alignment = Alignment(
                horizontal="center" if col_idx in (1, 2, 3, 5, 11) else "left",
                vertical="center",
                wrap_text=True,
            )
            if col_idx == 3 and sev in sev_fills:
                cell.fill = sev_fills[sev]
        ws_defects.row_dimensions[row_idx].height = 42
    ws_defects.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

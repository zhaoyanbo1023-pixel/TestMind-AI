# -*- coding: utf-8 -*-
"""数据备份与原子迁移服务：支持完整脱敏导出与拓扑事务恢复。"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

import db

SCHEMA_VERSION = 2

BACKUP_TABLES: list[str] = [
    "users",
    "projects",
    "project_members",
    "environments",
    "llm_models",
    "requirements",
    "test_cases",
    "test_runs",
    "run_results",
    "defects",
    "schedules",
    "webhook_tokens",
    "settings",
]

_REQUIRED_FIELDS: dict[str, set[str]] = {
    "users": {"id", "username", "password_hash", "role", "created_at"},
    "projects": {"id", "project_code", "name", "created_at"},
    "project_members": {"id", "project_id", "user_id", "role", "created_at"},
    "environments": {"id", "project_id", "name", "created_at"},
    "llm_models": {"id", "name", "base_url", "model_name", "created_at"},
    "requirements": {"id", "title", "module", "content", "created_at"},
    "test_cases": {"id", "case_code", "module", "title", "method", "endpoint", "expected_status", "created_at"},
    "test_runs": {"id", "run_code", "sut_version", "module", "total", "passed", "failed", "pass_rate", "duration_ms", "created_at"},
    "run_results": {"id", "run_id", "case_code", "method", "endpoint", "actual_status", "passed", "latency_ms"},
    "defects": {"id", "bug_code", "case_code", "title", "severity", "bug_type", "created_at"},
    "schedules": {"id", "project_id", "name", "created_at"},
    "webhook_tokens": {"id", "project_id", "name", "token_hash", "token_prefix", "created_at"},
    "settings": {"key", "value"},
}


def _sanitize_export_rows(table: str, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        if table == "users":
            d.pop("password", None)
        elif table == "environments":
            d.pop("auth_config", None)
        elif table == "llm_models":
            d.pop("api_key", None)
        elif table == "webhook_tokens":
            d.pop("token", None)
            d.pop("raw_token", None)
        elif table == "settings":
            if d.get("key") in ("llm_api_key", "api_key"):
                continue
        result.append(d)
    return result


def export_backup() -> dict[str, Any]:
    """导出全部业务与配置表（严禁包含明文密码、API Key 或 Webhook Token）。"""
    tables_data: dict[str, list[dict[str, Any]]] = {}
    with db._DB_LOCK:
        with db.get_conn() as conn:
            for table in BACKUP_TABLES:
                order_col = "key" if table == "settings" else "id"
                rows = conn.execute(f"SELECT * FROM {table} ORDER BY {order_col} ASC").fetchall()
                tables_data[table] = _sanitize_export_rows(table, rows)

    return {
        "schema_version": SCHEMA_VERSION,
        "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "tables": tables_data,
    }


def _validate_backup_payload(payload: Any) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(payload, dict):
        raise ValueError("备份文件格式无效：根节点必须为 JSON 对象")

    ver = payload.get("schema_version")
    if isinstance(ver, bool) or ver is None:
        raise ValueError("备份文件缺少有效的 schema_version")
    try:
        ver_int = int(ver)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"不支持的 schema_version: {ver}") from exc
    if ver_int != SCHEMA_VERSION:
        raise ValueError(f"不兼容的 schema_version: {ver_int}（当前支持 {SCHEMA_VERSION}）")

    tables = payload.get("tables")
    if not isinstance(tables, dict):
        raise ValueError("备份文件缺少有效的 tables 映射")

    for table in BACKUP_TABLES:
        if table not in tables:
            raise ValueError(f"备份文件缺少必需的数据表：{table}")
        rows = tables[table]
        if not isinstance(rows, list):
            raise ValueError(f"数据表 {table} 格式无效，必须为列表")
        required = _REQUIRED_FIELDS[table]
        for idx, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ValueError(f"数据表 {table} 第 {idx + 1} 行格式无效，必须为对象")
            missing = required - set(row.keys())
            if missing:
                raise ValueError(
                    f"数据表 {table} 第 {idx + 1} 行缺少必需字段：{', '.join(sorted(missing))}"
                )

    return tables


def import_backup(
    payload: dict[str, Any],
    actor_user: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """校验并在单事务内按外键拓扑顺序原子恢复全部数据。"""
    tables = _validate_backup_payload(payload)
    restored_counts: dict[str, int] = {}

    with db._DB_LOCK:
        with db.get_conn() as conn:
            table_cols: dict[str, list[str]] = {}
            for table in BACKUP_TABLES:
                cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
                table_cols[table] = cols

            try:
                conn.execute("BEGIN IMMEDIATE")

                for table in reversed(BACKUP_TABLES):
                    conn.execute(f"DELETE FROM {table}")

                for table in BACKUP_TABLES:
                    rows = tables[table]
                    valid_cols = table_cols[table]
                    valid_set = set(valid_cols)
                    count = 0
                    for row in rows:
                        if table == "settings" and row.get("key") in ("llm_api_key", "api_key"):
                            continue
                        insert_cols = [c for c in valid_cols if c in row and c in valid_set]
                        if not insert_cols:
                            continue
                        col_sql = ", ".join(insert_cols)
                        ph_sql = ", ".join("?" for _ in insert_cols)
                        vals = [row[c] for c in insert_cols]
                        conn.execute(
                            f"INSERT INTO {table} ({col_sql}) VALUES ({ph_sql})",
                            vals,
                        )
                        count += 1
                    restored_counts[table] = count

                for table in BACKUP_TABLES:
                    if table == "settings":
                        continue
                    try:
                        conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (table,))
                        max_id = conn.execute(
                            f"SELECT COALESCE(MAX(id), 0) FROM {table}"
                        ).fetchone()[0]
                        if int(max_id) > 0:
                            conn.execute(
                                "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)",
                                (table, int(max_id)),
                            )
                    except sqlite3.OperationalError:
                        pass

                conn.commit()
            except sqlite3.Error as exc:
                conn.rollback()
                raise ValueError(f"备份恢复写入失败，已原子回滚：{exc}") from exc
            except Exception as exc:
                conn.rollback()
                raise ValueError(f"备份恢复异常，已原子回滚：{exc}") from exc

    # 在事务提交之后记录审计日志
    db.write_audit_log(
        "backup.import",
        user_id=actor_user.get("id") if actor_user else None,
        username=str(actor_user.get("username", "system")) if actor_user else "system",
        role=str(actor_user.get("role", "")) if actor_user else "",
        resource_type="backup",
        detail_json={"schema_version": SCHEMA_VERSION, "restored_counts": restored_counts},
        status_code=200,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "restored_counts": restored_counts,
        "total_rows": sum(restored_counts.values()),
    }

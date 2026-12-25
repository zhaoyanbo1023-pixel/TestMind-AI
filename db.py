# -*- coding: utf-8 -*-
"""SQLite 数据层：14 张核心表、WAL 并发安全、自动列迁移、加密凭证与审计日志。"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta
from typing import Any

import security

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "testmind.db")

_DB_LOCK = threading.RLock()

PRESET_REQUIREMENTS = [
    {
        "key": "auth_login",
        "title": "用户登录认证接口（含安全与边界校验）",
        "module": "用户认证",
        "endpoint": "/sut/api/auth/login",
        "method": "POST",
        "content": (
            "【业务模块】用户登录认证\n"
            "【接口路径】POST /sut/api/auth/login\n"
            "【请求参数】username (string, 必填), password (string, 必填, 长度 6~32 位)\n"
            "【业务规则】\n"
            "1. 正确账号 tester / Pass123456 登录成功，返回 HTTP 200 与 JWT Token。\n"
            "2. 密码错误或账号不存在，返回 HTTP 401。\n"
            "3. password 缺失、为 null 或长度小于 6 位时，应拦截并返回 HTTP 400（不得触发 500 异常）。\n"
            "4. 用户名包含 SQL 注入特征（如 ' OR '1'='1）时必须严格拒绝，返回 HTTP 401。"
        ),
    },
    {
        "key": "coupon_apply",
        "title": "电商优惠券满减核销接口（满100减20）",
        "module": "优惠券核销",
        "endpoint": "/sut/api/coupons/apply",
        "method": "POST",
        "content": (
            "【业务模块】电商优惠券满减核销\n"
            "【接口路径】POST /sut/api/coupons/apply\n"
            "【请求参数】coupon_code (string, 券码 SAVE20), order_amount (number, 订单金额 > 0)\n"
            "【业务规则】\n"
            "1. 券码 SAVE20 规则为「满 100 元减 20 元」（含 100 元边界，即 order_amount >= 100）。\n"
            "2. 订单金额大于等于 100 时返回 HTTP 200，final_amount = order_amount - 20。\n"
            "3. 订单金额小于 100（如 99.9）时不可用，返回 HTTP 400。\n"
            "4. 订单金额为负数或 0（如 -50）属于非法入参，必须拦截并返回 HTTP 400。"
        ),
    },
    {
        "key": "order_refund_list",
        "title": "订单退款状态机与分页查询接口",
        "module": "订单管理",
        "endpoint": "/sut/api/orders/refund",
        "method": "POST",
        "content": (
            "【业务模块】订单退款与分页查询\n"
            "【接口路径】POST /sut/api/orders/refund & GET /sut/api/orders/list\n"
            "【业务规则】\n"
            "1. 已支付订单 ORD-1001 首次发起退款，返回 HTTP 200，状态变更为 refunded。\n"
            "2. 不存在的订单（如 ORD-9999）发起退款，返回 HTTP 404。\n"
            "3. 已完成退款的订单 ORD-1002 再次发起退款必须保证幂等性，返回 HTTP 409 拒绝重复退款。\n"
            "4. 分页查询 GET /sut/api/orders/list?page=1&page_size=0 时，page_size <= 0 应校验并返回 HTTP 400，不得发生除零 500 崩溃。"
        ),
    },
]


class _ClosingConnection(sqlite3.Connection):
    """离开 with 语句块时自动关闭连接，避免 Windows 下 WAL 文件句柄滞留。"""

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.close()


def get_db_path() -> str:
    return os.environ.get("TESTMIND_DB_PATH") or DB_PATH


def get_conn() -> sqlite3.Connection:
    db_file = get_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(db_file)), exist_ok=True)
    conn = sqlite3.connect(
        db_file,
        timeout=30.0,
        check_same_thread=False,
        factory=_ClosingConnection,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=30000;")
    return conn


def _now_str(offset_hours: int = 0) -> str:
    return (datetime.now() - timedelta(hours=offset_hours)).strftime("%Y-%m-%d %H:%M:%S")


def _to_json_str(val: Any, default: str = "{}") -> str:
    if val is None:
        return default
    if isinstance(val, str):
        return val
    return json.dumps(val, ensure_ascii=False)


def _parse_json(val: Any, default: Any) -> Any:
    if val is None or val == "":
        return default
    if isinstance(val, (dict, list)):
        return val
    try:
        return json.loads(val)
    except Exception:
        return default


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def get_setting(key: str, default: str = "") -> str:
    if key == "llm_api_key":
        with get_conn() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = 'llm_api_key_enc'").fetchone()
            return security.decrypt_secret(row["value"]) if row else default
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_llm_api_key(raw_key: str | None, *, clear: bool = False) -> None:
    with _DB_LOCK:
        with get_conn() as conn:
            if clear:
                for k in ("llm_api_key_enc", "llm_api_key_masked"):
                    conn.execute(
                        "INSERT INTO settings (key, value) VALUES (?, '') "
                        "ON CONFLICT(key) DO UPDATE SET value = ''",
                        (k,),
                    )
                conn.commit()
                return
            if security.is_masked_secret(raw_key):
                return
            enc = security.encrypt_secret(raw_key)
            masked = security.mask_secret(raw_key)
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('llm_api_key_enc', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (enc,),
            )
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('llm_api_key_masked', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (masked,),
            )
            conn.commit()


def set_setting(key: str, value: str) -> None:
    if key == "llm_api_key":
        set_llm_api_key(value, clear=False)
        return
    with _DB_LOCK:
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
            conn.commit()


def get_all_settings() -> dict[str, Any]:
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    cfg = {r["key"]: r["value"] for r in rows}
    has_key = bool(cfg.get("llm_api_key_enc"))
    return {
        "sut_version": cfg.get("sut_version", "v1.0"),
        "ai_mode": cfg.get("ai_mode", "local"),
        "llm_base_url": cfg.get("llm_base_url", "https://api.deepseek.com/v1"),
        "llm_model": cfg.get("llm_model", "deepseek-chat"),
        "has_api_key": has_key,
        "api_key_masked": cfg.get("llm_api_key_masked", "") if has_key else "",
        "schema_version": cfg.get("schema_version", "2"),
    }


# ---------------------------------------------------------------------------
# Schema Initialization & Auto-Migration
# ---------------------------------------------------------------------------

_MIGRATION_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "requirements": [
        ("project_id", "INTEGER NOT NULL DEFAULT 1"),
    ],
    "test_cases": [
        ("project_id", "INTEGER NOT NULL DEFAULT 1"),
        ("sort_order", "INTEGER NOT NULL DEFAULT 0"),
        ("headers_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("auth_override_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("extract_rules_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("assertions_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("timeout_ms", "INTEGER NOT NULL DEFAULT 10000"),
        ("tags_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("updated_at", "TEXT NOT NULL DEFAULT ''"),
    ],
    "test_runs": [
        ("project_id", "INTEGER NOT NULL DEFAULT 1"),
        ("env_id", "INTEGER"),
        ("env_name", "TEXT NOT NULL DEFAULT ''"),
        ("status", "TEXT NOT NULL DEFAULT 'completed'"),
        ("progress_total", "INTEGER NOT NULL DEFAULT 0"),
        ("progress_done", "INTEGER NOT NULL DEFAULT 0"),
        ("trigger_type", "TEXT NOT NULL DEFAULT 'manual'"),
        ("triggered_by", "TEXT NOT NULL DEFAULT ''"),
        ("concurrency", "INTEGER NOT NULL DEFAULT 1"),
        ("error_message", "TEXT NOT NULL DEFAULT ''"),
        ("finished_at", "TEXT NOT NULL DEFAULT ''"),
    ],
    "run_results": [
        ("project_id", "INTEGER NOT NULL DEFAULT 1"),
        ("request_headers_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("response_headers_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("extracted_vars_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("assertion_details_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("error_log", "TEXT NOT NULL DEFAULT ''"),
    ],
    "defects": [
        ("project_id", "INTEGER NOT NULL DEFAULT 1"),
        ("error_context", "TEXT NOT NULL DEFAULT ''"),
        ("assigned_to", "INTEGER"),
        ("updated_at", "TEXT NOT NULL DEFAULT ''"),
    ],
}


def _migrate_missing_columns(conn: sqlite3.Connection) -> None:
    for table, cols in _MIGRATION_COLUMNS.items():
        existing = {
            r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        for col_name, col_def in cols:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")


def init_db() -> None:
    with _DB_LOCK:
        with get_conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL DEFAULT '',
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'member',
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    last_login_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_code TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    owner_id INTEGER REFERENCES users(id),
                    default_env_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS project_members (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    role TEXT NOT NULL DEFAULT 'member',
                    created_at TEXT NOT NULL,
                    UNIQUE(project_id, user_id)
                );

                CREATE TABLE IF NOT EXISTS environments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    base_url TEXT NOT NULL DEFAULT '',
                    variables_json TEXT NOT NULL DEFAULT '{}',
                    headers_json TEXT NOT NULL DEFAULT '{}',
                    auth_type TEXT NOT NULL DEFAULT 'none',
                    auth_config_enc TEXT NOT NULL DEFAULT '',
                    auth_preview_json TEXT NOT NULL DEFAULT '{}',
                    is_default INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS llm_models (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER,
                    name TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT 'openai_compatible',
                    base_url TEXT NOT NULL,
                    model_name TEXT NOT NULL,
                    api_key_enc TEXT NOT NULL DEFAULT '',
                    api_key_masked TEXT NOT NULL DEFAULT '',
                    is_default INTEGER NOT NULL DEFAULT 0,
                    is_enabled INTEGER NOT NULL DEFAULT 1,
                    created_by INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS requirements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL DEFAULT 1,
                    title TEXT NOT NULL,
                    module TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS test_cases (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL DEFAULT 1,
                    case_code TEXT NOT NULL,
                    req_id INTEGER,
                    module TEXT NOT NULL,
                    title TEXT NOT NULL,
                    category TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    method TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    expected_status INTEGER NOT NULL,
                    expected_contains TEXT NOT NULL DEFAULT '',
                    precondition TEXT NOT NULL DEFAULT '',
                    steps TEXT NOT NULL DEFAULT '',
                    expected_result TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'ai_local',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    headers_json TEXT NOT NULL DEFAULT '{}',
                    auth_override_json TEXT NOT NULL DEFAULT '{}',
                    extract_rules_json TEXT NOT NULL DEFAULT '[]',
                    assertions_json TEXT NOT NULL DEFAULT '[]',
                    timeout_ms INTEGER NOT NULL DEFAULT 10000,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS test_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL DEFAULT 1,
                    env_id INTEGER,
                    env_name TEXT NOT NULL DEFAULT '',
                    run_code TEXT NOT NULL,
                    sut_version TEXT NOT NULL,
                    module TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'completed',
                    progress_total INTEGER NOT NULL DEFAULT 0,
                    progress_done INTEGER NOT NULL DEFAULT 0,
                    total INTEGER NOT NULL,
                    passed INTEGER NOT NULL,
                    failed INTEGER NOT NULL,
                    pass_rate REAL NOT NULL,
                    duration_ms REAL NOT NULL,
                    trigger_type TEXT NOT NULL DEFAULT 'manual',
                    triggered_by TEXT NOT NULL DEFAULT '',
                    concurrency INTEGER NOT NULL DEFAULT 1,
                    error_message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS run_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL DEFAULT 1,
                    run_id INTEGER NOT NULL,
                    case_id INTEGER,
                    case_code TEXT NOT NULL,
                    case_title TEXT NOT NULL,
                    category TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    method TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    request_headers_json TEXT NOT NULL DEFAULT '{}',
                    actual_status INTEGER NOT NULL,
                    expected_status INTEGER NOT NULL DEFAULT 200,
                    response_json TEXT NOT NULL,
                    response_headers_json TEXT NOT NULL DEFAULT '{}',
                    extracted_vars_json TEXT NOT NULL DEFAULT '{}',
                    assertion_details_json TEXT NOT NULL DEFAULT '[]',
                    passed INTEGER NOT NULL,
                    failure_reason TEXT NOT NULL DEFAULT '',
                    error_log TEXT NOT NULL DEFAULT '',
                    latency_ms REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS defects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL DEFAULT 1,
                    bug_code TEXT NOT NULL,
                    run_id INTEGER,
                    result_id INTEGER,
                    case_code TEXT NOT NULL,
                    title TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    bug_type TEXT NOT NULL,
                    repro_steps TEXT NOT NULL,
                    root_cause TEXT NOT NULL,
                    fix_suggestion TEXT NOT NULL,
                    fix_code_diff TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    engine_mode TEXT NOT NULL DEFAULT 'local',
                    error_context TEXT NOT NULL DEFAULT '',
                    assigned_to INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS schedules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    env_id INTEGER,
                    name TEXT NOT NULL,
                    module TEXT NOT NULL DEFAULT '全部模块',
                    case_ids_json TEXT NOT NULL DEFAULT '[]',
                    schedule_type TEXT NOT NULL DEFAULT 'interval',
                    interval_seconds INTEGER NOT NULL DEFAULT 3600,
                    cron_expr TEXT NOT NULL DEFAULT '',
                    concurrency INTEGER NOT NULL DEFAULT 1,
                    is_enabled INTEGER NOT NULL DEFAULT 1,
                    last_run_id INTEGER,
                    last_run_at TEXT NOT NULL DEFAULT '',
                    next_run_at TEXT NOT NULL DEFAULT '',
                    created_by INTEGER,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS webhook_tokens (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    env_id INTEGER,
                    name TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    token_prefix TEXT NOT NULL,
                    module TEXT NOT NULL DEFAULT '全部模块',
                    concurrency INTEGER NOT NULL DEFAULT 1,
                    is_enabled INTEGER NOT NULL DEFAULT 1,
                    last_triggered_at TEXT NOT NULL DEFAULT '',
                    created_by INTEGER,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    username TEXT NOT NULL DEFAULT 'system',
                    role TEXT NOT NULL DEFAULT '',
                    project_id INTEGER,
                    action TEXT NOT NULL,
                    resource_type TEXT NOT NULL DEFAULT '',
                    resource_id TEXT NOT NULL DEFAULT '',
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    ip_addr TEXT NOT NULL DEFAULT '',
                    status_code INTEGER NOT NULL DEFAULT 200,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

            _migrate_missing_columns(conn)

            now = _now_str()
            # 1. 确保默认项目 PRJ-001 (id=1) 及默认环境 (id=1) 存在，先于任何外键写入
            prj1 = conn.execute("SELECT id, default_env_id FROM projects WHERE id = 1").fetchone()
            if not prj1:
                conn.execute(
                    """
                    INSERT INTO projects (id, project_code, name, description, owner_id, default_env_id, created_at, updated_at)
                    VALUES (1, 'PRJ-001', '默认测试项目', '内置默认项目，包含标准接口测试靶场与演示套件', NULL, 1, ?, ?)
                    """,
                    (now, now),
                )
            env_count = conn.execute("SELECT COUNT(*) FROM environments WHERE project_id = 1").fetchone()[0]
            if env_count == 0:
                env1 = conn.execute("SELECT id FROM environments WHERE id = 1").fetchone()
                if not env1:
                    conn.execute(
                        """
                        INSERT INTO environments (
                            id, project_id, name, base_url, variables_json, headers_json,
                            auth_type, auth_config_enc, auth_preview_json, is_default, created_at, updated_at
                        ) VALUES (1, 1, '内置靶场环境', '', '{}', '{}', 'none', '', '{"has_secret": false}', 1, ?, ?)
                        """,
                        (now, now),
                    )
            if prj1 and not prj1["default_env_id"]:
                first_env = conn.execute(
                    "SELECT id FROM environments WHERE project_id = 1 ORDER BY is_default DESC, id ASC LIMIT 1"
                ).fetchone()
                if first_env:
                    conn.execute(
                        "UPDATE projects SET default_env_id = ? WHERE id = 1",
                        (first_env["id"],),
                    )

            # 2. 旧库 test_runs 回填
            conn.execute(
                """
                UPDATE test_runs
                SET progress_total = CASE WHEN progress_total = 0 AND total > 0 THEN total ELSE progress_total END,
                    progress_done = CASE WHEN progress_done = 0 AND (status = '' OR status = 'completed') AND total > 0 THEN total ELSE progress_done END,
                    env_id = COALESCE(env_id, 1),
                    env_name = CASE WHEN env_name = '' THEN '内置靶场环境' ELSE env_name END,
                    status = COALESCE(NULLIF(status, ''), 'completed')
                WHERE env_id IS NULL OR env_name = '' OR status = '' OR (progress_total = 0 AND total > 0)
                """
            )

            # 3. 默认系统设置
            defaults = {
                "sut_version": "v1.0",
                "ai_mode": "local",
                "llm_base_url": "https://api.deepseek.com/v1",
                "llm_model": "deepseek-chat",
                "llm_api_key_enc": "",
                "llm_api_key_masked": "",
                "schema_version": "2",
            }
            for k, v in defaults.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v)
                )

            # 4. 空库预置需求与基线运行记录（兼容已有测试回归）
            req_count = conn.execute("SELECT COUNT(*) FROM requirements").fetchone()[0]
            if req_count == 0:
                for item in PRESET_REQUIREMENTS:
                    conn.execute(
                        "INSERT INTO requirements (project_id, title, module, content, created_at) VALUES (1, ?, ?, ?, ?)",
                        (item["title"], item["module"], item["content"], _now_str(12)),
                    )

            run_count = conn.execute("SELECT COUNT(*) FROM test_runs").fetchone()[0]
            initialized = conn.execute(
                "SELECT value FROM settings WHERE key = 'db_initialized'"
            ).fetchone()
            if run_count == 0 and not initialized:
                conn.execute(
                    """
                    INSERT INTO test_runs (
                        project_id, env_id, env_name, run_code, sut_version, module,
                        status, progress_total, progress_done, total, passed, failed,
                        pass_rate, duration_ms, trigger_type, triggered_by, concurrency, created_at, finished_at
                    ) VALUES (1, 1, '内置靶场环境', 'RUN-BASE-01', 'v1.0', '全部模块', 'completed', 12, 12, 12, 6, 6, 50.0, 42.6, 'manual', 'system', 1, ?, ?)
                    """,
                    (_now_str(24), _now_str(24)),
                )
                conn.execute(
                    """
                    INSERT INTO test_runs (
                        project_id, env_id, env_name, run_code, sut_version, module,
                        status, progress_total, progress_done, total, passed, failed,
                        pass_rate, duration_ms, trigger_type, triggered_by, concurrency, created_at, finished_at
                    ) VALUES (1, 1, '内置靶场环境', 'RUN-BASE-02', 'v1.0', '用户认证', 'completed', 4, 4, 4, 2, 2, 50.0, 15.8, 'manual', 'system', 1, ?, ?)
                    """,
                    (_now_str(6), _now_str(6)),
                )

            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES ('db_initialized', '1')"
            )
            conn.commit()


# ---------------------------------------------------------------------------
# Code Generation & Demo Reset
# ---------------------------------------------------------------------------

_CODE_COLUMN_MAP = {
    "test_cases": "case_code",
    "test_runs": "run_code",
    "defects": "bug_code",
    "projects": "project_code",
}


def _max_numeric_suffix(conn: sqlite3.Connection, table: str, col: str, prefix: str) -> int:
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
    rows = conn.execute(f"SELECT {col} FROM {table} WHERE {col} LIKE ?", (f"{prefix}-%",)).fetchall()
    max_num = 0
    for r in rows:
        val = str(r[0] or "")
        m = pattern.match(val)
        if m:
            num = int(m.group(1))
            if num > max_num:
                max_num = num
    return max_num


def next_code(table: str, prefix: str, conn: sqlite3.Connection | None = None) -> str:
    if table not in _CODE_COLUMN_MAP:
        raise ValueError(f"Unsupported table for next_code: {table}")
    col = _CODE_COLUMN_MAP[table]
    with _DB_LOCK:
        if conn is not None:
            num = _max_numeric_suffix(conn, table, col, prefix) + 1
        else:
            with get_conn() as c:
                num = _max_numeric_suffix(c, table, col, prefix) + 1
    return f"{prefix}-{num:03d}"


def reset_demo_data(project_id: int | None = None) -> None:
    """清空用例、执行记录与缺陷单，回溯至初始 0 数据状态并切回 v1.0。"""
    with _DB_LOCK:
        with get_conn() as conn:
            if project_id is None:
                conn.execute("DELETE FROM defects")
                conn.execute("DELETE FROM run_results")
                conn.execute("DELETE FROM test_runs")
                conn.execute("DELETE FROM test_cases")
                try:
                    conn.execute(
                        "DELETE FROM sqlite_sequence WHERE name IN ('defects', 'run_results', 'test_runs', 'test_cases')"
                    )
                except sqlite3.OperationalError:
                    pass
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('sut_version', 'v1.0') "
                    "ON CONFLICT(key) DO UPDATE SET value = 'v1.0'"
                )
            else:
                pid = int(project_id)
                conn.execute("DELETE FROM defects WHERE project_id = ?", (pid,))
                conn.execute("DELETE FROM run_results WHERE project_id = ?", (pid,))
                conn.execute("DELETE FROM test_runs WHERE project_id = ?", (pid,))
                conn.execute("DELETE FROM test_cases WHERE project_id = ?", (pid,))
                if pid == 1:
                    conn.execute(
                        "INSERT INTO settings (key, value) VALUES ('sut_version', 'v1.0') "
                        "ON CONFLICT(key) DO UPDATE SET value = 'v1.0'"
                    )
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES ('db_initialized', '1')"
            )
            conn.commit()


# ---------------------------------------------------------------------------
# Users CRUD
# ---------------------------------------------------------------------------


def sanitize_user(user: dict[str, Any] | sqlite3.Row | None) -> dict[str, Any] | None:
    if user is None:
        return None
    d = dict(user)
    d.pop("password_hash", None)
    return d


def count_users() -> int:
    with get_conn() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])


def count_active_admins() -> int:
    with get_conn() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1"
            ).fetchone()[0]
        )


def get_user_by_id(user_id: int, *, include_hash: bool = False) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
    if not row:
        return None
    return dict(row) if include_hash else sanitize_user(row)


def get_user_by_username(username: str, *, include_hash: bool = False) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (str(username),)).fetchone()
    if not row:
        return None
    return dict(row) if include_hash else sanitize_user(row)


def list_users() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
    return [sanitize_user(r) for r in rows if r is not None]


def create_user(
    username: str,
    password_hash: str,
    role: str = "member",
    display_name: str = "",
    is_active: int = 1,
) -> dict[str, Any]:
    now = _now_str()
    with _DB_LOCK:
        with get_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO users (username, display_name, password_hash, role, is_active, created_at, last_login_at)
                VALUES (?, ?, ?, ?, ?, ?, '')
                """,
                (username, display_name or username, password_hash, role, int(is_active), now),
            )
            uid = cur.lastrowid
            row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            conn.commit()
    return sanitize_user(row)  # type: ignore[return-value]


def update_user(user_id: int, **fields: Any) -> dict[str, Any] | None:
    allowed = {"display_name", "password_hash", "role", "is_active", "last_login_at"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return get_user_by_id(user_id)
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    params = list(updates.values()) + [int(user_id)]
    with _DB_LOCK:
        with get_conn() as conn:
            conn.execute(f"UPDATE users SET {set_clause} WHERE id = ?", params)
            conn.commit()
            row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
    return sanitize_user(row)


def update_user_last_login(user_id: int) -> None:
    update_user(user_id, last_login_at=_now_str())


# ---------------------------------------------------------------------------
# Projects & Members CRUD
# ---------------------------------------------------------------------------


def list_projects(user_id: int | None = None) -> list[dict[str, Any]]:
    with get_conn() as conn:
        if user_id is None:
            rows = conn.execute("SELECT * FROM projects ORDER BY id ASC").fetchall()
        else:
            rows = conn.execute(
                """
                SELECT p.*, pm.role AS member_role
                FROM projects p
                INNER JOIN project_members pm ON pm.project_id = p.id
                WHERE pm.user_id = ?
                ORDER BY p.id ASC
                """,
                (int(user_id),),
            ).fetchall()
    return [dict(r) for r in rows]


def list_user_project_ids(user_id: int) -> list[int]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT project_id FROM project_members WHERE user_id = ? ORDER BY project_id ASC",
            (int(user_id),),
        ).fetchall()
    return [int(r["project_id"]) for r in rows]


def get_project(project_id: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM projects WHERE id = ?", (int(project_id),)).fetchone()
    return dict(row) if row else None


def get_project_by_code(project_code: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM projects WHERE project_code = ?", (str(project_code),)
        ).fetchone()
    return dict(row) if row else None


def create_project(
    name: str,
    description: str = "",
    owner_id: int | None = None,
) -> dict[str, Any]:
    now = _now_str()
    with _DB_LOCK:
        with get_conn() as conn:
            code = next_code("projects", "PRJ", conn=conn)
            cur = conn.execute(
                """
                INSERT INTO projects (project_code, name, description, owner_id, default_env_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, NULL, ?, ?)
                """,
                (code, name, description, owner_id, now, now),
            )
            pid = cur.lastrowid
            env_cur = conn.execute(
                """
                INSERT INTO environments (
                    project_id, name, base_url, variables_json, headers_json,
                    auth_type, auth_config_enc, auth_preview_json, is_default, created_at, updated_at
                ) VALUES (?, '默认环境', '', '{}', '{}', 'none', '', '{"has_secret": false}', 1, ?, ?)
                """,
                (pid, now, now),
            )
            conn.execute(
                "UPDATE projects SET default_env_id = ? WHERE id = ?",
                (env_cur.lastrowid, pid),
            )
            if owner_id is not None:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO project_members (project_id, user_id, role, created_at)
                    VALUES (?, ?, 'admin', ?)
                    """,
                    (pid, int(owner_id), now),
                )
            conn.commit()
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
    return dict(row)


def update_project(project_id: int, **fields: Any) -> dict[str, Any] | None:
    allowed = {"name", "description", "default_env_id", "owner_id"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return get_project(project_id)
    updates["updated_at"] = _now_str()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    params = list(updates.values()) + [int(project_id)]
    with _DB_LOCK:
        with get_conn() as conn:
            conn.execute(f"UPDATE projects SET {set_clause} WHERE id = ?", params)
            conn.commit()
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (int(project_id),)).fetchone()
    return dict(row) if row else None


def delete_project(project_id: int) -> bool:
    pid = int(project_id)
    with _DB_LOCK:
        with get_conn() as conn:
            existing = conn.execute("SELECT id FROM projects WHERE id = ?", (pid,)).fetchone()
            if not existing:
                return False
            conn.execute("DELETE FROM defects WHERE project_id = ?", (pid,))
            conn.execute("DELETE FROM run_results WHERE project_id = ?", (pid,))
            conn.execute("DELETE FROM test_runs WHERE project_id = ?", (pid,))
            conn.execute("DELETE FROM test_cases WHERE project_id = ?", (pid,))
            conn.execute("DELETE FROM requirements WHERE project_id = ?", (pid,))
            conn.execute("DELETE FROM llm_models WHERE project_id = ?", (pid,))
            conn.execute("DELETE FROM projects WHERE id = ?", (pid,))
            conn.commit()
    return True


def get_project_member(project_id: int, user_id: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM project_members WHERE project_id = ? AND user_id = ?",
            (int(project_id), int(user_id)),
        ).fetchone()
    return dict(row) if row else None


def list_project_members(project_id: int) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT pm.id, pm.project_id, pm.user_id, pm.role, pm.created_at,
                   u.username, u.display_name, u.role AS global_role, u.is_active
            FROM project_members pm
            INNER JOIN users u ON u.id = pm.user_id
            WHERE pm.project_id = ?
            ORDER BY pm.id ASC
            """,
            (int(project_id),),
        ).fetchall()
    return [dict(r) for r in rows]


def upsert_project_member(project_id: int, user_id: int, role: str = "member") -> dict[str, Any]:
    now = _now_str()
    with _DB_LOCK:
        with get_conn() as conn:
            conn.execute(
                """
                INSERT INTO project_members (project_id, user_id, role, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(project_id, user_id) DO UPDATE SET role = excluded.role
                """,
                (int(project_id), int(user_id), role, now),
            )
            conn.commit()
            row = conn.execute(
                """
                SELECT pm.*, u.username, u.display_name, u.role AS global_role, u.is_active
                FROM project_members pm
                INNER JOIN users u ON u.id = pm.user_id
                WHERE pm.project_id = ? AND pm.user_id = ?
                """,
                (int(project_id), int(user_id)),
            ).fetchone()
    return dict(row)


def remove_project_member(project_id: int, user_id: int) -> bool:
    with _DB_LOCK:
        with get_conn() as conn:
            cur = conn.execute(
                "DELETE FROM project_members WHERE project_id = ? AND user_id = ?",
                (int(project_id), int(user_id)),
            )
            conn.commit()
            return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Environments CRUD (with Fernet Auth Secrets)
# ---------------------------------------------------------------------------


def _build_auth_preview(auth_type: str, auth_config: dict[str, Any]) -> dict[str, Any]:
    if auth_type == "bearer":
        token = str(auth_config.get("token", ""))
        return {
            "has_secret": bool(token),
            "token_masked": security.mask_secret(token),
        }
    if auth_type == "basic":
        username = str(auth_config.get("username", ""))
        password = str(auth_config.get("password", ""))
        return {
            "username": username,
            "has_secret": bool(password),
            "password_masked": security.mask_secret(password),
        }
    if auth_type == "apikey":
        val = str(auth_config.get("value", ""))
        return {
            "in": str(auth_config.get("in", "header")),
            "name": str(auth_config.get("name", "X-API-Key")),
            "has_secret": bool(val),
            "value_masked": security.mask_secret(val),
        }
    return {"has_secret": False}


def _format_env_row(row: sqlite3.Row | dict[str, Any], *, include_secret: bool = False) -> dict[str, Any]:
    d = dict(row)
    enc = d.pop("auth_config_enc", "")
    d["variables"] = _parse_json(d.get("variables_json"), {})
    d["headers"] = _parse_json(d.get("headers_json"), {})
    d["auth_preview"] = _parse_json(d.get("auth_preview_json"), {"has_secret": False})
    if include_secret:
        raw_cfg = security.decrypt_secret(enc) if enc else ""
        d["auth_config"] = _parse_json(raw_cfg, {}) if raw_cfg else {}
    return d


def list_environments(project_id: int) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM environments WHERE project_id = ? ORDER BY is_default DESC, id ASC",
            (int(project_id),),
        ).fetchall()
    return [_format_env_row(r, include_secret=False) for r in rows]


def get_environment(env_id: int, *, include_secret: bool = False) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM environments WHERE id = ?", (int(env_id),)).fetchone()
    if not row:
        return None
    return _format_env_row(row, include_secret=include_secret)


def get_default_environment(project_id: int, *, include_secret: bool = False) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM environments WHERE project_id = ? ORDER BY is_default DESC, id ASC LIMIT 1",
            (int(project_id),),
        ).fetchone()
    if not row:
        return None
    return _format_env_row(row, include_secret=include_secret)


def _merge_auth_config(
    auth_type: str,
    incoming_cfg: dict[str, Any] | None,
    existing_cfg: dict[str, Any] | None = None,
    *,
    clear_auth: bool = False,
) -> tuple[str, str]:
    if clear_auth or auth_type == "none":
        return "", json.dumps({"has_secret": False}, ensure_ascii=False)

    merged = dict(existing_cfg or {})
    if isinstance(incoming_cfg, dict):
        for k, v in incoming_cfg.items():
            if k in ("token", "password", "value"):
                if not security.is_masked_secret(None if v is None else str(v)):
                    merged[k] = str(v)
            else:
                merged[k] = v

    preview = _build_auth_preview(auth_type, merged)
    enc = security.encrypt_secret(json.dumps(merged, ensure_ascii=False)) if merged else ""
    return enc, json.dumps(preview, ensure_ascii=False)


def create_environment(project_id: int, data: dict[str, Any]) -> dict[str, Any]:
    now = _now_str()
    pid = int(project_id)
    auth_type = str(data.get("auth_type", "none") or "none").lower()
    if auth_type not in ("none", "bearer", "basic", "apikey"):
        auth_type = "none"

    auth_cfg_in = data.get("auth_config")
    if isinstance(auth_cfg_in, str):
        auth_cfg_in = _parse_json(auth_cfg_in, {})
    auth_enc, preview_json = _merge_auth_config(auth_type, auth_cfg_in, None)

    is_default = 1 if data.get("is_default") else 0
    variables_json = _to_json_str(data.get("variables", data.get("variables_json", {})), "{}")
    headers_json = _to_json_str(data.get("headers", data.get("headers_json", {})), "{}")

    with _DB_LOCK:
        with get_conn() as conn:
            if is_default:
                conn.execute("UPDATE environments SET is_default = 0 WHERE project_id = ?", (pid,))
            cur = conn.execute(
                """
                INSERT INTO environments (
                    project_id, name, base_url, variables_json, headers_json,
                    auth_type, auth_config_enc, auth_preview_json, is_default, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    str(data.get("name", "新环境")).strip() or "新环境",
                    str(data.get("base_url", "")).strip(),
                    variables_json,
                    headers_json,
                    auth_type,
                    auth_enc,
                    preview_json,
                    is_default,
                    now,
                    now,
                ),
            )
            env_id = cur.lastrowid
            if is_default:
                conn.execute("UPDATE projects SET default_env_id = ? WHERE id = ?", (env_id, pid))
            conn.commit()
            row = conn.execute("SELECT * FROM environments WHERE id = ?", (env_id,)).fetchone()
    return _format_env_row(row, include_secret=False)


def update_environment(env_id: int, data: dict[str, Any]) -> dict[str, Any] | None:
    with _DB_LOCK:
        with get_conn() as conn:
            row = conn.execute("SELECT * FROM environments WHERE id = ?", (int(env_id),)).fetchone()
            if not row:
                return None
            existing = _format_env_row(row, include_secret=True)
            pid = int(existing["project_id"])

            auth_type = str(data.get("auth_type", existing["auth_type"]) or "none").lower()
            if auth_type not in ("none", "bearer", "basic", "apikey"):
                auth_type = existing["auth_type"]

            clear_auth = bool(data.get("clear_auth", False))
            if "auth_config" in data or "auth_type" in data or clear_auth:
                incoming_cfg = data.get("auth_config")
                if isinstance(incoming_cfg, str):
                    incoming_cfg = _parse_json(incoming_cfg, {})
                prev_cfg = existing.get("auth_config") if auth_type == existing["auth_type"] else {}
                auth_enc, preview_json = _merge_auth_config(
                    auth_type, incoming_cfg, prev_cfg, clear_auth=clear_auth
                )
            else:
                auth_enc = row["auth_config_enc"]
                preview_json = row["auth_preview_json"]

            is_default = (
                1 if data["is_default"] else 0
            ) if "is_default" in data else int(existing["is_default"])
            if is_default:
                conn.execute("UPDATE environments SET is_default = 0 WHERE project_id = ?", (pid,))

            variables_json = (
                _to_json_str(data.get("variables", data.get("variables_json")), "{}")
                if ("variables" in data or "variables_json" in data)
                else existing["variables_json"]
            )
            headers_json = (
                _to_json_str(data.get("headers", data.get("headers_json")), "{}")
                if ("headers" in data or "headers_json" in data)
                else existing["headers_json"]
            )

            now = _now_str()
            conn.execute(
                """
                UPDATE environments
                SET name = ?, base_url = ?, variables_json = ?, headers_json = ?,
                    auth_type = ?, auth_config_enc = ?, auth_preview_json = ?,
                    is_default = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    str(data.get("name", existing["name"])).strip() or existing["name"],
                    str(data.get("base_url", existing["base_url"])).strip(),
                    variables_json,
                    headers_json,
                    auth_type,
                    auth_enc,
                    preview_json,
                    is_default,
                    now,
                    int(env_id),
                ),
            )
            if is_default:
                conn.execute("UPDATE projects SET default_env_id = ? WHERE id = ?", (int(env_id), pid))
            conn.commit()
            updated = conn.execute("SELECT * FROM environments WHERE id = ?", (int(env_id),)).fetchone()
    return _format_env_row(updated, include_secret=False)


def delete_environment(env_id: int) -> bool:
    with _DB_LOCK:
        with get_conn() as conn:
            cur = conn.execute("DELETE FROM environments WHERE id = ?", (int(env_id),))
            conn.commit()
            return cur.rowcount > 0


# ---------------------------------------------------------------------------
# LLM Models CRUD
# ---------------------------------------------------------------------------


def _format_model_row(row: sqlite3.Row | dict[str, Any], *, include_secret: bool = False) -> dict[str, Any]:
    d = dict(row)
    enc = d.pop("api_key_enc", "")
    d["has_api_key"] = bool(enc)
    if not d["has_api_key"]:
        d["api_key_masked"] = ""
    if include_secret:
        d["api_key"] = security.decrypt_secret(enc) if enc else ""
    return d


def list_llm_models(
    project_id: int | None = None,
    *,
    include_global: bool = True,
    allowed_project_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    with get_conn() as conn:
        if project_id is not None:
            if include_global:
                rows = conn.execute(
                    "SELECT * FROM llm_models WHERE project_id IS NULL OR project_id = ? ORDER BY project_id IS NOT NULL DESC, is_default DESC, id ASC",
                    (int(project_id),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM llm_models WHERE project_id = ? ORDER BY is_default DESC, id ASC",
                    (int(project_id),),
                ).fetchall()
        elif allowed_project_ids is not None:
            if allowed_project_ids:
                placeholders = ",".join("?" for _ in allowed_project_ids)
                rows = conn.execute(
                    f"SELECT * FROM llm_models WHERE project_id IS NULL OR project_id IN ({placeholders}) ORDER BY is_default DESC, id ASC",
                    allowed_project_ids,
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM llm_models WHERE project_id IS NULL ORDER BY is_default DESC, id ASC"
                ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM llm_models ORDER BY project_id IS NULL DESC, is_default DESC, id ASC"
            ).fetchall()
    return [_format_model_row(r, include_secret=False) for r in rows]


def get_llm_model(model_id: int, *, include_secret: bool = False) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM llm_models WHERE id = ?", (int(model_id),)).fetchone()
    if not row:
        return None
    return _format_model_row(row, include_secret=include_secret)


def get_effective_llm_model(project_id: int | None = None) -> dict[str, Any] | None:
    with get_conn() as conn:
        if project_id is not None:
            row = conn.execute(
                "SELECT * FROM llm_models WHERE project_id = ? AND is_default = 1 AND is_enabled = 1 ORDER BY id DESC LIMIT 1",
                (int(project_id),),
            ).fetchone()
            if row:
                return _format_model_row(row, include_secret=True)
        row = conn.execute(
            "SELECT * FROM llm_models WHERE project_id IS NULL AND is_default = 1 AND is_enabled = 1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row:
            return _format_model_row(row, include_secret=True)
    return None


def create_llm_model(data: dict[str, Any], created_by: int | None = None) -> dict[str, Any]:
    now = _now_str()
    pid = data.get("project_id")
    pid = int(pid) if pid not in (None, "", "null") else None

    raw_key = str(data.get("api_key", "") or "").strip()
    if security.is_masked_secret(raw_key):
        api_key_enc = ""
        api_key_masked = ""
    else:
        api_key_enc = security.encrypt_secret(raw_key)
        api_key_masked = security.mask_secret(raw_key)

    is_default = 1 if data.get("is_default") else 0
    is_enabled = 1 if data.get("is_enabled", 1) else 0

    with _DB_LOCK:
        with get_conn() as conn:
            if is_default:
                if pid is None:
                    conn.execute("UPDATE llm_models SET is_default = 0 WHERE project_id IS NULL")
                else:
                    conn.execute("UPDATE llm_models SET is_default = 0 WHERE project_id = ?", (pid,))
            cur = conn.execute(
                """
                INSERT INTO llm_models (
                    project_id, name, provider, base_url, model_name,
                    api_key_enc, api_key_masked, is_default, is_enabled,
                    created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    str(data.get("name", "")).strip() or str(data.get("model_name", "默认模型")),
                    str(data.get("provider", "openai_compatible") or "openai_compatible"),
                    str(data.get("base_url", "")).strip(),
                    str(data.get("model_name", "")).strip(),
                    api_key_enc,
                    api_key_masked,
                    is_default,
                    is_enabled,
                    created_by,
                    now,
                    now,
                ),
            )
            mid = cur.lastrowid
            conn.commit()
            row = conn.execute("SELECT * FROM llm_models WHERE id = ?", (mid,)).fetchone()
    return _format_model_row(row, include_secret=False)


def update_llm_model(model_id: int, data: dict[str, Any]) -> dict[str, Any] | None:
    with _DB_LOCK:
        with get_conn() as conn:
            existing = conn.execute("SELECT * FROM llm_models WHERE id = ?", (int(model_id),)).fetchone()
            if not existing:
                return None

            pid = existing["project_id"]
            if "project_id" in data:
                val = data["project_id"]
                pid = int(val) if val not in (None, "", "null") else None

            api_key_enc = existing["api_key_enc"]
            api_key_masked = existing["api_key_masked"]
            if bool(data.get("clear_api_key", False)):
                api_key_enc = ""
                api_key_masked = ""
            elif "api_key" in data:
                raw_key = str(data.get("api_key") or "").strip()
                if not security.is_masked_secret(raw_key):
                    api_key_enc = security.encrypt_secret(raw_key)
                    api_key_masked = security.mask_secret(raw_key)

            is_default = (
                1 if data["is_default"] else 0
            ) if "is_default" in data else int(existing["is_default"])
            if is_default:
                if pid is None:
                    conn.execute("UPDATE llm_models SET is_default = 0 WHERE project_id IS NULL")
                else:
                    conn.execute("UPDATE llm_models SET is_default = 0 WHERE project_id = ?", (pid,))

            is_enabled = (
                1 if data["is_enabled"] else 0
            ) if "is_enabled" in data else int(existing["is_enabled"])

            now = _now_str()
            conn.execute(
                """
                UPDATE llm_models
                SET project_id = ?, name = ?, provider = ?, base_url = ?, model_name = ?,
                    api_key_enc = ?, api_key_masked = ?, is_default = ?, is_enabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    pid,
                    str(data.get("name", existing["name"])).strip() or existing["name"],
                    str(data.get("provider", existing["provider"])).strip() or existing["provider"],
                    str(data.get("base_url", existing["base_url"])).strip(),
                    str(data.get("model_name", existing["model_name"])).strip(),
                    api_key_enc,
                    api_key_masked,
                    is_default,
                    is_enabled,
                    now,
                    int(model_id),
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM llm_models WHERE id = ?", (int(model_id),)).fetchone()
    return _format_model_row(row, include_secret=False)


def delete_llm_model(model_id: int) -> bool:
    with _DB_LOCK:
        with get_conn() as conn:
            cur = conn.execute("DELETE FROM llm_models WHERE id = ?", (int(model_id),))
            conn.commit()
            return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Test Cases CRUD (Preserves Legacy Signatures + Project Isolation)
# ---------------------------------------------------------------------------


def list_cases(
    module: str | None = None,
    category: str | None = None,
    project_id: int | None = None,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM test_cases WHERE 1=1"
    params: list[Any] = []
    if project_id is not None:
        sql += " AND project_id = ?"
        params.append(int(project_id))
    if module and module != "全部模块":
        sql += " AND module = ?"
        params.append(module)
    if category and category != "全部类型":
        sql += " AND category = ?"
        params.append(category)
    sql += " ORDER BY sort_order ASC, id ASC"
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def get_case(case_id: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM test_cases WHERE id = ?", (int(case_id),)).fetchone()
    return dict(row) if row else None


def _parse_int(
    val: Any,
    field_name: str,
    *,
    default: int | None = None,
    allow_none: bool = False,
) -> int | None:
    if val is None or val == "":
        if allow_none:
            return None
        if default is not None:
            return default
        raise ValueError(f"{field_name} 必须为整数")
    if isinstance(val, bool):
        raise ValueError(f"{field_name} 必须为有效整数")
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须为有效整数") from exc


def _normalize_priority(val: Any, default: str = "P1") -> str:
    if val is None or str(val).strip() == "":
        return default
    p = str(val).strip().upper()
    return p if p in ("P0", "P1", "P2") else default


def save_cases_batch(
    cases: list[dict[str, Any]],
    replace_module: str | None = None,
    project_id: int | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(cases, list):
        raise ValueError("cases 必须为列表")

    parsed_rows: list[tuple[Any, ...]] = []
    explicit_pid = _parse_int(project_id, "project_id", allow_none=True) if project_id is not None else None
    for idx, c in enumerate(cases, start=1):
        if not isinstance(c, dict):
            raise ValueError(f"第 {idx} 条用例格式无效，必须为对象")
        pid = explicit_pid if explicit_pid is not None else _parse_int(c.get("project_id"), "project_id", default=1)
        req_id = _parse_int(c.get("req_id"), "req_id", allow_none=True)
        expected_status = _parse_int(c.get("expected_status"), "expected_status", default=200)
        sort_order = _parse_int(c.get("sort_order"), "sort_order", default=idx)
        timeout_ms = _parse_int(c.get("timeout_ms"), "timeout_ms", default=10000)
        if timeout_ms is not None and timeout_ms <= 0:
            raise ValueError("timeout_ms 必须大于 0")
        priority = _normalize_priority(c.get("priority"), default="P1")
        parsed_rows.append((
            c,
            pid,
            req_id,
            expected_status,
            sort_order,
            timeout_ms,
            priority,
        ))

    saved: list[dict[str, Any]] = []
    with _DB_LOCK:
        with get_conn() as conn:
            if replace_module:
                if explicit_pid is not None:
                    conn.execute(
                        "DELETE FROM test_cases WHERE module = ? AND project_id = ?",
                        (replace_module, int(explicit_pid)),
                    )
                else:
                    conn.execute("DELETE FROM test_cases WHERE module = ?", (replace_module,))
            max_num = _max_numeric_suffix(conn, "test_cases", "case_code", "TC")
            now = _now_str()
            for c, pid, req_id, expected_status, sort_order, timeout_ms, priority in parsed_rows:
                if c.get("case_code"):
                    code = str(c["case_code"])
                else:
                    max_num += 1
                    code = f"TC-{max_num:03d}"

                payload = _to_json_str(c.get("payload_json", "{}"), "{}")
                headers_json = _to_json_str(c.get("headers_json", "{}"), "{}")
                auth_override_json = _to_json_str(c.get("auth_override_json", "{}"), "{}")
                extract_rules_json = _to_json_str(c.get("extract_rules_json", "[]"), "[]")
                assertions_json = _to_json_str(c.get("assertions_json", "[]"), "[]")
                tags_json = _to_json_str(c.get("tags_json", "[]"), "[]")

                cur = conn.execute(
                    """
                    INSERT INTO test_cases (
                        project_id, case_code, req_id, module, title, category, priority,
                        method, endpoint, payload_json, expected_status,
                        expected_contains, precondition, steps, expected_result,
                        source, sort_order, headers_json, auth_override_json,
                        extract_rules_json, assertions_json, timeout_ms, tags_json,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pid,
                        code,
                        req_id,
                        c.get("module", "通用模块"),
                        c.get("title", "未命名用例"),
                        c.get("category", "等价类划分"),
                        priority,
                        str(c.get("method", "POST")).upper(),
                        c.get("endpoint", "/sut/api/auth/login"),
                        payload,
                        expected_status,
                        c.get("expected_contains", ""),
                        c.get("precondition", "系统服务运行正常"),
                        c.get("steps", "发送接口请求并验证返回状态码与响应体"),
                        c.get("expected_result", f"HTTP {expected_status}"),
                        c.get("source", "ai_local"),
                        sort_order,
                        headers_json,
                        auth_override_json,
                        extract_rules_json,
                        assertions_json,
                        timeout_ms,
                        tags_json,
                        now,
                        now,
                    ),
                )
                row = conn.execute("SELECT * FROM test_cases WHERE id = ?", (cur.lastrowid,)).fetchone()
                saved.append(dict(row))
            conn.commit()
    return saved


def update_case(case_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(fields, dict):
        raise ValueError("更新字段必须为对象")

    parsed_expected_status = (
        _parse_int(fields["expected_status"], "expected_status")
        if "expected_status" in fields
        else None
    )
    parsed_sort_order = (
        _parse_int(fields["sort_order"], "sort_order")
        if "sort_order" in fields
        else None
    )
    parsed_timeout_ms = (
        _parse_int(fields["timeout_ms"], "timeout_ms")
        if "timeout_ms" in fields
        else None
    )
    if parsed_timeout_ms is not None and parsed_timeout_ms <= 0:
        raise ValueError("timeout_ms 必须大于 0")
    has_req_id = "req_id" in fields
    parsed_req_id = _parse_int(fields["req_id"], "req_id", allow_none=True) if has_req_id else None

    with _DB_LOCK:
        with get_conn() as conn:
            existing = conn.execute("SELECT * FROM test_cases WHERE id = ?", (int(case_id),)).fetchone()
            if not existing:
                return None
            payload = _to_json_str(fields.get("payload_json", existing["payload_json"]), "{}")
            headers_json = _to_json_str(fields.get("headers_json", existing["headers_json"]), "{}")
            auth_override_json = _to_json_str(
                fields.get("auth_override_json", existing["auth_override_json"]), "{}"
            )
            extract_rules_json = _to_json_str(
                fields.get("extract_rules_json", existing["extract_rules_json"]), "[]"
            )
            assertions_json = _to_json_str(
                fields.get("assertions_json", existing["assertions_json"]), "[]"
            )
            tags_json = _to_json_str(fields.get("tags_json", existing["tags_json"]), "[]")
            priority = (
                _normalize_priority(fields["priority"], default=existing["priority"])
                if "priority" in fields
                else existing["priority"]
            )

            conn.execute(
                """
                UPDATE test_cases
                SET req_id = ?, title = ?, module = ?, category = ?, priority = ?, method = ?,
                    endpoint = ?, payload_json = ?, expected_status = ?, expected_contains = ?,
                    precondition = ?, steps = ?, expected_result = ?,
                    sort_order = ?, headers_json = ?, auth_override_json = ?,
                    extract_rules_json = ?, assertions_json = ?, timeout_ms = ?,
                    tags_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    parsed_req_id if has_req_id else existing["req_id"],
                    fields.get("title", existing["title"]),
                    fields.get("module", existing["module"]),
                    fields.get("category", existing["category"]),
                    priority,
                    str(fields.get("method", existing["method"])).upper(),
                    fields.get("endpoint", existing["endpoint"]),
                    payload,
                    parsed_expected_status if parsed_expected_status is not None else int(existing["expected_status"]),
                    fields.get("expected_contains", existing["expected_contains"]),
                    fields.get("precondition", existing["precondition"]),
                    fields.get("steps", existing["steps"]),
                    fields.get("expected_result", existing["expected_result"]),
                    parsed_sort_order if parsed_sort_order is not None else int(existing["sort_order"]),
                    headers_json,
                    auth_override_json,
                    extract_rules_json,
                    assertions_json,
                    parsed_timeout_ms if parsed_timeout_ms is not None else int(existing["timeout_ms"]),
                    tags_json,
                    _now_str(),
                    int(case_id),
                ),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM test_cases WHERE id = ?", (int(case_id),)).fetchone()
    return dict(updated)


def delete_case(case_id: int) -> bool:
    with _DB_LOCK:
        with get_conn() as conn:
            cur = conn.execute("DELETE FROM test_cases WHERE id = ?", (int(case_id),))
            conn.commit()
            return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Test Runs, Run Results & Defects Helpers
# ---------------------------------------------------------------------------


def list_runs(project_id: int | None = None, limit: int = 20) -> list[dict[str, Any]]:
    with get_conn() as conn:
        if project_id is not None:
            rows = conn.execute(
                "SELECT * FROM test_runs WHERE project_id = ? ORDER BY id DESC LIMIT ?",
                (int(project_id), int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM test_runs ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
    return [dict(r) for r in rows]


def get_run(run_id: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM test_runs WHERE id = ?", (int(run_id),)).fetchone()
    return dict(row) if row else None


def list_run_results(run_id: int) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM run_results WHERE run_id = ? ORDER BY id ASC",
            (int(run_id),),
        ).fetchall()
    return [dict(r) for r in rows]


def get_run_result(result_id: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM run_results WHERE id = ?", (int(result_id),)).fetchone()
    return dict(row) if row else None


def list_defects(project_id: int | None = None, status: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM defects WHERE 1=1"
    params: list[Any] = []
    if project_id is not None:
        sql += " AND project_id = ?"
        params.append(int(project_id))
    if status:
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY id DESC"
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def get_defect(defect_id: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM defects WHERE id = ?", (int(defect_id),)).fetchone()
    return dict(row) if row else None


def update_defect(defect_id: int, **fields: Any) -> dict[str, Any] | None:
    allowed = {"status", "assigned_to", "severity"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return get_defect(defect_id)
    updates["updated_at"] = _now_str()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    params = list(updates.values()) + [int(defect_id)]
    with _DB_LOCK:
        with get_conn() as conn:
            conn.execute(f"UPDATE defects SET {set_clause} WHERE id = ?", params)
            conn.commit()
            row = conn.execute("SELECT * FROM defects WHERE id = ?", (int(defect_id),)).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Schedules & Webhook Tokens CRUD
# ---------------------------------------------------------------------------


def list_schedules(
    project_id: int | None = None,
    *,
    enabled_only: bool = False,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM schedules WHERE 1=1"
    params: list[Any] = []
    if project_id is not None:
        sql += " AND project_id = ?"
        params.append(int(project_id))
    if enabled_only:
        sql += " AND is_enabled = 1"
    sql += " ORDER BY id DESC"
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def get_schedule(schedule_id: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM schedules WHERE id = ?", (int(schedule_id),)).fetchone()
    return dict(row) if row else None


def create_schedule(
    project_id: int,
    data: dict[str, Any],
    created_by: int | None = None,
) -> dict[str, Any]:
    now = _now_str()
    case_ids_json = _to_json_str(data.get("case_ids", data.get("case_ids_json", [])), "[]")
    with _DB_LOCK:
        with get_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO schedules (
                    project_id, env_id, name, module, case_ids_json, schedule_type,
                    interval_seconds, cron_expr, concurrency, is_enabled,
                    next_run_at, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(project_id),
                    data.get("env_id"),
                    str(data.get("name", "定时巡检任务")).strip() or "定时巡检任务",
                    str(data.get("module", "全部模块") or "全部模块"),
                    case_ids_json,
                    str(data.get("schedule_type", "interval") or "interval"),
                    max(1, int(data.get("interval_seconds", 3600) or 3600)),
                    str(data.get("cron_expr", "") or "").strip(),
                    max(1, min(10, int(data.get("concurrency", 1) or 1))),
                    1 if data.get("is_enabled", 1) else 0,
                    str(data.get("next_run_at", "") or ""),
                    created_by,
                    now,
                ),
            )
            sid = cur.lastrowid
            conn.commit()
            row = conn.execute("SELECT * FROM schedules WHERE id = ?", (sid,)).fetchone()
    return dict(row)


def update_schedule(schedule_id: int, data: dict[str, Any]) -> dict[str, Any] | None:
    with _DB_LOCK:
        with get_conn() as conn:
            existing = conn.execute("SELECT * FROM schedules WHERE id = ?", (int(schedule_id),)).fetchone()
            if not existing:
                return None
            case_ids_json = (
                _to_json_str(data.get("case_ids", data.get("case_ids_json")), "[]")
                if ("case_ids" in data or "case_ids_json" in data)
                else existing["case_ids_json"]
            )
            conn.execute(
                """
                UPDATE schedules
                SET env_id = ?, name = ?, module = ?, case_ids_json = ?, schedule_type = ?,
                    interval_seconds = ?, cron_expr = ?, concurrency = ?, is_enabled = ?,
                    last_run_id = ?, last_run_at = ?, next_run_at = ?
                WHERE id = ?
                """,
                (
                    data.get("env_id", existing["env_id"]),
                    str(data.get("name", existing["name"])).strip() or existing["name"],
                    str(data.get("module", existing["module"]) or "全部模块"),
                    case_ids_json,
                    str(data.get("schedule_type", existing["schedule_type"]) or "interval"),
                    max(1, int(data.get("interval_seconds", existing["interval_seconds"]) or 3600)),
                    str(data.get("cron_expr", existing["cron_expr"]) or "").strip(),
                    max(1, min(10, int(data.get("concurrency", existing["concurrency"]) or 1))),
                    1 if data.get("is_enabled", existing["is_enabled"]) else 0,
                    data.get("last_run_id", existing["last_run_id"]),
                    str(data.get("last_run_at", existing["last_run_at"]) or ""),
                    str(data.get("next_run_at", existing["next_run_at"]) or ""),
                    int(schedule_id),
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM schedules WHERE id = ?", (int(schedule_id),)).fetchone()
    return dict(row)


def delete_schedule(schedule_id: int) -> bool:
    with _DB_LOCK:
        with get_conn() as conn:
            cur = conn.execute("DELETE FROM schedules WHERE id = ?", (int(schedule_id),))
            conn.commit()
            return cur.rowcount > 0


def _sanitize_webhook_row(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    d.pop("token_hash", None)
    return d


def list_webhook_tokens(project_id: int) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM webhook_tokens WHERE project_id = ? ORDER BY id DESC",
            (int(project_id),),
        ).fetchall()
    return [_sanitize_webhook_row(r) for r in rows if r is not None]


def get_webhook_token(webhook_id: int) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM webhook_tokens WHERE id = ?", (int(webhook_id),)).fetchone()
    return _sanitize_webhook_row(row)


def get_webhook_by_hash(token_hash: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM webhook_tokens WHERE token_hash = ?", (str(token_hash),)
        ).fetchone()
    return dict(row) if row else None


def create_webhook_token(
    project_id: int,
    name: str,
    token_hash: str,
    token_prefix: str,
    *,
    env_id: int | None = None,
    module: str = "全部模块",
    concurrency: int = 1,
    created_by: int | None = None,
) -> dict[str, Any]:
    now = _now_str()
    with _DB_LOCK:
        with get_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO webhook_tokens (
                    project_id, env_id, name, token_hash, token_prefix,
                    module, concurrency, is_enabled, last_triggered_at, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, '', ?, ?)
                """,
                (
                    int(project_id),
                    env_id,
                    str(name).strip() or "CI/CD Webhook",
                    token_hash,
                    token_prefix,
                    module or "全部模块",
                    max(1, min(10, int(concurrency or 1))),
                    created_by,
                    now,
                ),
            )
            wid = cur.lastrowid
            conn.commit()
            row = conn.execute("SELECT * FROM webhook_tokens WHERE id = ?", (wid,)).fetchone()
    return _sanitize_webhook_row(row)  # type: ignore[return-value]


def touch_webhook_triggered(webhook_id: int) -> None:
    with _DB_LOCK:
        with get_conn() as conn:
            conn.execute(
                "UPDATE webhook_tokens SET last_triggered_at = ? WHERE id = ?",
                (_now_str(), int(webhook_id)),
            )
            conn.commit()


def delete_webhook_token(webhook_id: int) -> bool:
    with _DB_LOCK:
        with get_conn() as conn:
            cur = conn.execute("DELETE FROM webhook_tokens WHERE id = ?", (int(webhook_id),))
            conn.commit()
            return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Audit Logs
# ---------------------------------------------------------------------------


def write_audit_log(
    action: str,
    *,
    user_id: int | None = None,
    username: str = "system",
    role: str = "",
    project_id: int | None = None,
    resource_type: str = "",
    resource_id: str | int = "",
    detail_json: dict[str, Any] | str | None = None,
    ip_addr: str = "",
    status_code: int = 200,
) -> int:
    raw_detail = _to_json_str(detail_json, "{}")
    safe_detail = security.redact_text(raw_detail)
    now = _now_str()
    with _DB_LOCK:
        with get_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO audit_logs (
                    user_id, username, role, project_id, action,
                    resource_type, resource_id, detail_json, ip_addr, status_code, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    str(username or "system"),
                    str(role or ""),
                    project_id,
                    str(action),
                    str(resource_type or ""),
                    str(resource_id or ""),
                    safe_detail,
                    str(ip_addr or ""),
                    int(status_code),
                    now,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)


def list_audit_logs(
    *,
    page: int = 1,
    page_size: int = 50,
    action: str | None = None,
    username: str | None = None,
    project_id: int | None = None,
) -> dict[str, Any]:
    page = max(1, int(page))
    page_size = max(1, min(200, int(page_size)))
    where = "WHERE 1=1"
    params: list[Any] = []
    if action:
        where += " AND action LIKE ?"
        params.append(f"%{action.strip()}%")
    if username:
        where += " AND username = ?"
        params.append(username.strip())
    if project_id is not None:
        where += " AND project_id = ?"
        params.append(int(project_id))

    offset = (page - 1) * page_size
    with get_conn() as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM audit_logs {where}", params).fetchone()[0])
        rows = conn.execute(
            f"SELECT * FROM audit_logs {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [page_size, offset],
        ).fetchall()
    return {
        "logs": [dict(r) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }

# -*- coding: utf-8 -*-
"""TestMind AI 企业级升级全链路验收测试套件 (R1–R6)。"""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from typing import Any

import pytest
from flask import Flask, jsonify, request as flask_request
from openpyxl import load_workbook
from werkzeug.serving import make_server

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKUP_DIR = os.path.join(os.path.dirname(PROJECT_DIR), "TestMind-AI-Demo-Backup")

if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)


# ---------------------------------------------------------------------------
# Shared Helpers & Local HTTP Fixtures (Zero External Network Dependency)
# ---------------------------------------------------------------------------


def _auth_hdr(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _register_user(client, username: str, password: str = "Pass123456", role: str | None = None):
    payload: dict[str, Any] = {
        "username": username,
        "password": password,
        "display_name": username,
    }
    if role is not None:
        payload["role"] = role
    return client.post("/api/auth/register", json=payload)


def _login_user(client, username: str, password: str = "Pass123456"):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def _poll_run_until_done(client, token: str, run_id: int, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_data: dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = client.get(f"/api/runs/{run_id}/status", headers=_auth_hdr(token))
        assert resp.status_code == 200
        last_data = resp.get_json()
        if last_data.get("status") in ("completed", "failed"):
            return last_data
        time.sleep(0.05)
    raise AssertionError(f"异步执行超时未结束: {last_data}")


def _build_env_app(tmp_path, monkeypatch, db_name: str = "enterprise.db"):
    db_file = tmp_path / db_name
    monkeypatch.setenv("TESTMIND_DB_PATH", str(db_file))
    monkeypatch.setenv("TESTMIND_ENABLE_SCHEDULER", "0")
    import app as app_module
    import test_runner

    flask_app = app_module.create_app()
    flask_app.config["TESTING"] = True
    return flask_app, flask_app.test_client(), test_runner, db_file


@pytest.fixture()
def env_ctx(tmp_path, monkeypatch):
    flask_app, client, test_runner, db_file = _build_env_app(tmp_path, monkeypatch)
    reg = _register_user(client, "admin_root", "AdminRoot123")
    assert reg.status_code == 201
    admin_data = reg.get_json()
    try:
        yield {
            "app": flask_app,
            "client": client,
            "admin_token": admin_data["token"],
            "admin_user": admin_data["user"],
            "db_file": db_file,
            "tmp_path": tmp_path,
        }
    finally:
        test_runner.wait_for_pending_runs(timeout=10.0)


@pytest.fixture()
def local_target_server():
    """在本地随机端口启动真实 HTTP 目标服务，用于测试真实请求、Auth、变量链与断言。"""
    target_app = Flask("testmind_local_target")

    @target_app.route("/api/v1/login", methods=["POST"])
    def target_login():
        body = flask_request.get_json(silent=True) or {}
        if body.get("username") == "alice" and body.get("password") == "secret123":
            resp = jsonify({
                "token": "live_tok_xyz99",
                "user": {"id": 7, "name": "alice"},
            })
            resp.headers["X-Request-Id"] = "req-7788"
            return resp, 200
        return jsonify({"error": "invalid credentials"}), 401

    @target_app.route("/api/v1/profile", methods=["GET"])
    def target_profile():
        auth = flask_request.headers.get("Authorization", "")
        if auth != "Bearer live_tok_xyz99":
            return jsonify({"error": "unauthorized"}), 401
        return jsonify({
            "id": 7,
            "username": "alice",
            "uid_param": flask_request.args.get("uid", ""),
            "rid_param": flask_request.args.get("rid", ""),
            "custom_hdr": flask_request.headers.get("X-Client-Header", ""),
            "prev_status": flask_request.headers.get("X-Prev-Status", ""),
            "items": [{"sku": "A1"}, {"sku": "B2"}],
            "score": 95,
        }), 200

    @target_app.route("/api/v1/basic-check", methods=["GET"])
    def target_basic():
        auth = flask_request.headers.get("Authorization", "")
        expected = "Basic " + base64.b64encode(b"basic_u:basic_p").decode("ascii")
        if auth != expected:
            return jsonify({"error": "bad basic auth"}), 401
        return jsonify({"ok": True, "auth": "basic"}), 200

    @target_app.route("/api/v1/apikey-check", methods=["GET"])
    def target_apikey():
        api_key = flask_request.args.get("api_key") or flask_request.headers.get("X-API-Key")
        if api_key != "key_val_8899":
            return jsonify({"error": "missing apikey"}), 401
        return jsonify({
            "ok": True,
            "existing": flask_request.args.get("existing", ""),
        }), 200

    @target_app.route("/api/v1/override-none", methods=["GET"])
    def target_override_none():
        has_auth = "Authorization" in flask_request.headers
        return jsonify({"has_auth": has_auth}), 200 if not has_auth else 400

    @target_app.route("/api/v1/items", methods=["GET", "POST"])
    def target_items():
        if flask_request.method == "POST":
            body = flask_request.get_json(silent=True) or {}
            if not body.get("name"):
                return jsonify({"error": "name required"}), 400
            return jsonify({"id": 101, "name": body["name"]}), 201
        return jsonify({"items": [{"id": 1, "name": "item-1"}], "total": 1}), 200

    @target_app.route("/api/v1/boom", methods=["GET"])
    def target_boom():
        return (
            "Traceback (most recent call last):\n"
            "  File \"handler.py\", line 42, in handle\n"
            "KeyError: 'missing_field'",
            500,
        )

    @target_app.route("/api/v1/slow", methods=["GET"])
    def target_slow():
        time.sleep(0.25)
        return jsonify({"ok": True, "slow": True}), 200

    server = make_server("127.0.0.1", 0, target_app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture()
def mock_llm_server():
    """在本地随机端口启动模拟 OpenAI 兼容大模型服务，记录请求并支持故障模式切换。"""
    state: dict[str, Any] = {"mode": "ok", "calls": []}
    llm_app = Flask("testmind_mock_llm")

    @llm_app.route("/v1/chat/completions", methods=["POST"])
    def chat_completions():
        auth = flask_request.headers.get("Authorization", "")
        body = flask_request.get_json(silent=True) or {}
        state["calls"].append({"auth": auth, "body": body})

        if state["mode"] == "error_500":
            return jsonify({"error": f"upstream failure with key {auth}"}), 500
        if auth != "Bearer sk-mock-valid-key-9999":
            return jsonify({"error": f"unauthorized {auth}"}), 401

        messages = body.get("messages") or []
        sys_msg = str(messages[0].get("content", "")) if messages else ""
        user_msg = str(messages[-1].get("content", "")) if messages else ""
        if len(messages) == 1 and "OK" in user_msg:
            return jsonify({"choices": [{"message": {"content": "OK"}}]}), 200

        if "缺陷分析" in sys_msg or "根因" in sys_msg:
            diag = {
                "title": "【LLM诊断】Mock 上下文根因定位",
                "severity": "P0",
                "bug_type": "服务端契约/异常故障",
                "repro_steps": "1. 发起接口请求\n2. 复现失败状态",
                "root_cause": "Mock LLM 结合请求/响应堆栈定位到上游字段校验缺失。",
                "fix_suggestion": "补充前置校验并返回规范 HTTP 400。",
                "fix_code_diff": "- raw = payload['x']\n+ raw = payload.get('x')",
            }
            content = "```json\n" + json.dumps(diag, ensure_ascii=False) + "\n```"
            return jsonify({"choices": [{"message": {"content": content}}]}), 200

        generated = [
            {
                "module": "MockLLM模块",
                "title": "LLM上下文正向用例：校验完整规格",
                "category": "等价类划分",
                "priority": "P0",
                "method": "POST",
                "endpoint": "/api/v1/items",
                "headers_json": json.dumps({"X-From-LLM": "yes"}),
                "payload_json": json.dumps({"name": "llm-item"}),
                "expected_status": 201,
                "expected_contains": "llm-item",
                "assertions_json": json.dumps([
                    {"type": "status", "op": "eq", "expected": 201},
                    {"type": "schema", "path": "$", "expected_type": "object", "required_fields": ["id", "name"]},
                ]),
                "extract_rules_json": "[]",
                "precondition": "Mock LLM 生成",
                "steps": "提交合法负载",
                "expected_result": "返回 201",
            }
        ]
        content = "```json\n" + json.dumps(generated, ensure_ascii=False) + "\n```"
        return jsonify({"choices": [{"message": {"content": content}}]}), 200

    server = make_server("127.0.0.1", 0, llm_app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/v1", state
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# R1: Backup Completeness & Local Independence
# ---------------------------------------------------------------------------


def test_r1_backup_exists_and_runs_independently(tmp_path):
    assert os.path.isdir(BACKUP_DIR), f"缺少备份目录: {BACKUP_DIR}"
    assert os.path.isfile(os.path.join(BACKUP_DIR, "一键启动.bat"))
    assert os.path.isdir(os.path.join(BACKUP_DIR, "汇报材料"))
    assert os.path.isfile(os.path.join(BACKUP_DIR, "static", "slides.html"))

    orig_db = os.path.join(BACKUP_DIR, "data", "testmind.db")
    assert os.path.isfile(orig_db)
    before_stat = os.stat(orig_db)

    # 复制一份备份库到 tmp_path，确保独立启动验证绝不修改原备份目录中的数据库
    db_copy = tmp_path / "backup_verify.db"
    shutil.copy2(orig_db, db_copy)

    script = (
        "import json, sys\n"
        f"sys.path.insert(0, {BACKUP_DIR!r})\n"
        "import app as b_app\n"
        "flask_app = b_app.create_app()\n"
        "flask_app.config['TESTING'] = True\n"
        "c = flask_app.test_client()\n"
        "h = c.get('/api/health')\n"
        "s = c.get('/slides')\n"
        "d = c.get('/api/dashboard')\n"
        "out = {\n"
        "  'health_code': h.status_code,\n"
        "  'health_json': h.get_json(),\n"
        "  'slides_code': s.status_code,\n"
        "  'slides_count': s.get_data(as_text=True).count('class=\"slide '),\n"
        "  'dash_code': d.status_code,\n"
        "  'dash_keys': sorted(d.get_json().keys()),\n"
        "}\n"
        "print(json.dumps(out, ensure_ascii=False))\n"
    )
    env = os.environ.copy()
    env["TESTMIND_DB_PATH"] = str(db_copy)
    env.pop("PYTHONPATH", None)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=BACKUP_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, f"备份独立运行失败: {proc.stderr}"
    res = json.loads(proc.stdout.strip().splitlines()[-1])
    assert res["health_code"] == 200
    assert res["health_json"]["status"] == "ok"
    assert res["slides_code"] == 200
    assert res["slides_count"] == 8
    assert res["dash_code"] == 200
    assert "kpis" in res["dash_keys"]

    after_stat = os.stat(orig_db)
    assert after_stat.st_mtime == before_stat.st_mtime
    assert after_stat.st_size == before_stat.st_size


# ---------------------------------------------------------------------------
# R2: Multi-Project, Multi-Env, Auth/Headers/Var Chaining, Spec Import & Assertions
# ---------------------------------------------------------------------------


def test_r2_multi_project_isolation_and_real_http_chaining(env_ctx, local_target_server):
    client = env_ctx["client"]
    tok = env_ctx["admin_token"]

    # 创建第二个项目 PRJ-002
    p2_resp = client.post(
        "/api/projects",
        headers=_auth_hdr(tok),
        json={"name": "订单微服务真实测试", "description": "R2 多项目与变量链验证"},
    )
    assert p2_resp.status_code == 201
    p2 = p2_resp.get_json()["project"]
    pid2 = p2["id"]
    assert p2["project_code"] == "PRJ-002"

    # 配置默认环境指向本地真实 HTTP 服务，带公共 Header 与初始变量
    env_resp = client.post(
        "/api/environments",
        headers=_auth_hdr(tok),
        json={
            "project_id": pid2,
            "name": "本地测试环境",
            "base_url": local_target_server,
            "variables": {"login_user": "alice", "login_pwd": "secret123", "uid": "7"},
            "headers": {"X-Client-Header": "env-val", "X-Env": "dev"},
            "auth_type": "bearer",
            "auth_config": {"token": "env_fallback_token"},
            "is_default": True,
        },
    )
    assert env_resp.status_code == 201
    env2 = env_resp.get_json()["environment"]
    assert env2["auth_preview"]["has_secret"] is True
    assert "env_fallback_token" not in json.dumps(env2)

    # 1. 登录用例：auth_override=none，提取 auth_token / req_id / login_status
    # 2. 画像用例：使用 {{auth_token}}、{{req_id}}、{{$timestamp}}、{{$uuid}} 及多维度断言
    # 3. override-none 用例：验证 auth_override_json={"auth_type":"none"} 会剥离环境 Bearer
    cases_payload = [
        {
            "module": "真实链路",
            "title": "01-真实登录并提取 Token",
            "category": "等价类划分",
            "priority": "P0",
            "method": "POST",
            "endpoint": "/api/v1/login",
            "payload_json": {"username": "{{login_user}}", "password": "{{login_pwd}}"},
            "auth_override_json": {"auth_type": "none"},
            "extract_rules_json": [
                {"var": "auth_token", "from": "json", "path": "$.token"},
                {"var": "req_id", "from": "header", "path": "X-Request-Id"},
                {"var": "login_status", "from": "status"},
            ],
            "assertions_json": [
                {"type": "status", "op": "eq", "expected": 200},
                {"type": "header", "name": "X-Request-Id", "op": "regex", "expected": r"^req-\d+$"},
                {"type": "jsonpath", "path": "$.user.id", "op": "eq", "expected": 7},
                {"type": "schema", "path": "$", "expected_type": "object", "required_fields": ["token", "user"]},
            ],
            "expected_status": 200,
        },
        {
            "module": "真实链路",
            "title": "02-携带提取变量查询用户信息",
            "category": "等价类划分",
            "priority": "P0",
            "method": "GET",
            "endpoint": "/api/v1/profile?uid={{uid}}&rid={{req_id}}&ts={{$timestamp}}&trace={{$uuid}}",
            "headers_json": {
                "Authorization": "Bearer {{auth_token}}",
                "X-Prev-Status": "{{login_status}}",
            },
            "assertions_json": [
                {"type": "status", "op": "eq", "expected": 200},
                {"type": "jsonpath", "path": "$.username", "op": "eq", "expected": "alice"},
                {"type": "jsonpath", "path": "$.rid_param", "op": "eq", "expected": "req-7788"},
                {"type": "jsonpath", "path": "$.custom_hdr", "op": "eq", "expected": "env-val"},
                {"type": "jsonpath", "path": "$.prev_status", "op": "eq", "expected": "200"},
                {"type": "jsonpath", "path": "$.items", "op": "length_gte", "expected": 2},
                {"type": "jsonpath", "path": "$.score", "op": "gt", "expected": 90},
                {"type": "latency_ms", "op": "lte", "expected": 3000},
                {"type": "body_contains", "expected": "alice"},
            ],
            "expected_status": 200,
        },
        {
            "module": "真实链路",
            "title": "03-auth_override none 剥离环境鉴权",
            "category": "安全性测试",
            "priority": "P1",
            "method": "GET",
            "endpoint": "/api/v1/override-none",
            "auth_override_json": {"auth_type": "none"},
            "assertions_json": [
                {"type": "status", "op": "eq", "expected": 200},
                {"type": "jsonpath", "path": "$.has_auth", "op": "eq", "expected": False},
            ],
            "expected_status": 200,
        },
    ]
    save_resp = client.post(
        "/api/cases/batch-save",
        headers=_auth_hdr(tok),
        json={"project_id": pid2, "cases": cases_payload},
    )
    assert save_resp.status_code == 201
    assert save_resp.get_json()["saved_count"] == 3

    # 传入 concurrency=3，因存在 extract_rules_json 应自动降级为串行执行并给出提示
    run_resp = client.post(
        "/api/runner/execute",
        headers=_auth_hdr(tok),
        json={"project_id": pid2, "env_id": env2["id"], "concurrency": 3},
    )
    assert run_resp.status_code == 200
    run_data = run_resp.get_json()
    assert run_data["run"]["concurrency"] == 1
    assert "降级" in run_data["run"]["error_message"] or "串行" in run_data["run"]["error_message"]
    assert run_data["run"]["passed"] == 3
    assert run_data["run"]["failed"] == 0
    assert run_data["run"]["pass_rate"] == 100.0
    extracted = json.loads(run_data["results"][0]["extracted_vars_json"])
    assert extracted["auth_token"] == "live_tok_xyz99"
    assert extracted["req_id"] == "req-7788"

    # 验证 PRJ-001 用例和运行记录未被 PRJ-002 污染
    p1_cases = client.get("/api/cases?project_id=1", headers=_auth_hdr(tok)).get_json()["cases"]
    assert len(p1_cases) == 0


def test_r2_auth_modes_concurrent_exec_and_assertion_failures(env_ctx, local_target_server):
    client = env_ctx["client"]
    tok = env_ctx["admin_token"]

    pid = client.post("/api/projects", headers=_auth_hdr(tok), json={"name": "鉴权与并发测试"}).get_json()["project"]["id"]

    # Basic Auth 环境 + 用例级 APIKey(Query) 覆盖 + 并发执行（无 extract_rules_json）
    env_basic = client.post(
        "/api/environments",
        headers=_auth_hdr(tok),
        json={
            "project_id": pid,
            "name": "BasicAuth环境",
            "base_url": local_target_server,
            "auth_type": "basic",
            "auth_config": {"username": "basic_u", "password": "basic_p"},
            "is_default": True,
        },
    ).get_json()["environment"]

    cases = [
        {
            "module": "鉴权并发",
            "title": f"并发Basic校验-{i}",
            "method": "GET",
            "endpoint": "/api/v1/basic-check",
            "expected_status": 200,
        }
        for i in range(3)
    ] + [
        {
            "module": "鉴权并发",
            "title": "APIKey Query 合并校验",
            "method": "GET",
            "endpoint": "/api/v1/apikey-check?existing=1",
            "auth_override_json": {"auth_type": "apikey", "in": "query", "name": "api_key", "value": "key_val_8899"},
            "assertions_json": [
                {"type": "status", "op": "eq", "expected": 200},
                {"type": "jsonpath", "path": "$.existing", "op": "eq", "expected": "1"},
            ],
            "expected_status": 200,
        },
        {
            "module": "鉴权并发",
            "title": "慢接口耗时SLA与Schema失败校验",
            "method": "GET",
            "endpoint": "/api/v1/slow",
            "assertions_json": [
                {"type": "status", "op": "eq", "expected": 200},
                {"type": "latency_ms", "op": "lte", "expected": 30},
                {"type": "schema", "path": "$", "expected_type": "object", "required_fields": ["missing_key"]},
                {"type": "header", "name": "X-Not-Exists", "op": "exists"},
            ],
            "expected_status": 200,
        },
    ]
    client.post("/api/cases/batch-save", headers=_auth_hdr(tok), json={"project_id": pid, "cases": cases})

    res = client.post(
        "/api/runner/execute",
        headers=_auth_hdr(tok),
        json={"project_id": pid, "env_id": env_basic["id"], "concurrency": 4},
    )
    assert res.status_code == 200
    body = res.get_json()
    assert body["run"]["concurrency"] == 4
    assert body["run"]["total"] == 5
    assert body["run"]["passed"] == 4
    assert body["run"]["failed"] == 1
    fail_row = next(r for r in body["results"] if r["passed"] == 0)
    assert "key_val_8899" not in json.dumps(body)
    assert "basic_p" not in json.dumps(body)
    details = json.loads(fail_row["assertion_details_json"])
    assert any(d["type"] == "latency_ms" and d["passed"] is False for d in details)
    assert any(d["type"] == "schema" and d["passed"] is False for d in details)
    assert any(d["type"] == "header" and d["passed"] is False for d in details)


@pytest.mark.parametrize("fmt,content", [
    (
        "openapi",
        """
openapi: 3.0.3
info:
  title: 循环引用测试API
  version: "1.0"
servers:
  - url: http://127.0.0.1:8000
components:
  schemas:
    Node:
      type: object
      required: [id, name]
      properties:
        id:
          type: integer
        name:
          type: string
        parent:
          $ref: "#/components/schemas/Node"
paths:
  /nodes:
    post:
      tags: [节点管理]
      summary: 创建节点
      requestBody:
        required: true
        content:
          application/json:
            schema:
              $ref: "#/components/schemas/Node"
      responses:
        "201":
          description: Created
          content:
            application/json:
              schema:
                $ref: "#/components/schemas/Node"
""",
    ),
    (
        "swagger",
        json.dumps({
            "swagger": "2.0",
            "info": {"title": "Swagger2 Demo", "version": "2.0"},
            "host": "api.local",
            "basePath": "/v2",
            "paths": {
                "/orders/{id}": {
                    "get": {
                        "tags": ["订单"],
                        "summary": "获取订单详情",
                        "parameters": [
                            {"name": "id", "in": "path", "required": True, "type": "integer", "example": 88},
                            {"name": "detail", "in": "query", "type": "boolean", "default": True},
                        ],
                        "responses": {"200": {"description": "ok"}},
                    }
                }
            },
        }),
    ),
    (
        "postman",
        json.dumps({
            "info": {"name": "支付集合", "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
            "auth": {"type": "bearer", "bearer": [{"key": "token", "value": "{{auth_token}}"}]},
            "item": [
                {
                    "name": "交易目录",
                    "item": [
                        {
                            "name": "创建支付单",
                            "request": {
                                "method": "POST",
                                "header": [{"key": "X-Trace", "value": "pm-1"}],
                                "url": {"raw": "/api/v1/pay?dry=0"},
                                "body": {"mode": "raw", "raw": "{\"amount\": 99.5}"},
                            },
                        }
                    ],
                }
            ],
        }),
    ),
])
def test_r2_spec_import_formats_cyclic_ref_and_negative(env_ctx, fmt, content):
    client = env_ctx["client"]
    tok = env_ctx["admin_token"]

    resp = client.post(
        "/api/import/spec",
        headers=_auth_hdr(tok),
        json={
            "project_id": 1,
            "format": fmt,
            "content": content,
            "auto_save": True,
            "generate_negative_cases": True,
        },
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["spec_type"] == fmt
    assert data["saved_count"] >= 2
    assert any(c["category"] in ("异常流测试", "安全性测试", "边界值分析") for c in data["cases"])


def test_r2_spec_import_multipart_and_malformed_400(env_ctx):
    client = env_ctx["client"]
    tok = env_ctx["admin_token"]

    bad_resp = client.post(
        "/api/import/spec",
        headers=_auth_hdr(tok),
        json={"project_id": 1, "format": "auto", "content": "{not_valid_json_or_spec"},
    )
    assert bad_resp.status_code == 400
    assert "error" in bad_resp.get_json()

    valid_spec = json.dumps({
        "openapi": "3.0.0",
        "info": {"title": "FileUploadAPI", "version": "1.0"},
        "paths": {"/ping": {"get": {"summary": "Ping", "responses": {"200": {"description": "OK"}}}}},
    })
    up_resp = client.post(
        "/api/import/spec",
        headers=_auth_hdr(tok),
        data={
            "project_id": "1",
            "format": "auto",
            "auto_save": "true",
            "file": (io.BytesIO(valid_spec.encode("utf-8")), "openapi.json"),
        },
        content_type="multipart/form-data",
    )
    assert up_resp.status_code == 200
    assert up_resp.get_json()["saved_count"] == 1


# ---------------------------------------------------------------------------
# R3: Multi-Model CRUD, Real AI Context, Fallback & Credential Security
# ---------------------------------------------------------------------------


def test_r3_multi_model_ai_context_fallback_and_secret_security(env_ctx, mock_llm_server, local_target_server):
    client = env_ctx["client"]
    tok = env_ctx["admin_token"]
    llm_url, llm_state = mock_llm_server

    raw_secret = "sk-mock-valid-key-9999"
    # 1. 创建全局大模型配置并校验响应无明文 Key
    create_m = client.post(
        "/api/models",
        headers=_auth_hdr(tok),
        json={
            "name": "LocalMockLLM",
            "base_url": llm_url,
            "model_name": "mock-gpt",
            "api_key": raw_secret,
            "is_default": True,
            "is_enabled": True,
        },
    )
    assert create_m.status_code == 201
    m_obj = create_m.get_json()["model"]
    mid = m_obj["id"]
    assert m_obj["has_api_key"] is True
    assert m_obj["api_key_masked"] == "sk-****9999"
    assert raw_secret not in json.dumps(m_obj)

    # 2. 更新模型时传入脱敏占位符 "sk-****9999" 和空串 "" 均不得覆盖真实密钥
    upd_masked = client.put(
        f"/api/models/{mid}",
        headers=_auth_hdr(tok),
        json={"name": "LocalMockLLM-V2", "api_key": "sk-****9999"},
    )
    assert upd_masked.status_code == 200
    upd_empty = client.put(
        f"/api/models/{mid}",
        headers=_auth_hdr(tok),
        json={"api_key": ""},
    )
    assert upd_empty.status_code == 200
    assert upd_empty.get_json()["model"]["has_api_key"] is True

    # 3. 连通性测试应成功命中 Mock LLM
    conn_res = client.post(f"/api/models/{mid}/test", headers=_auth_hdr(tok), json={})
    assert conn_res.status_code == 200
    assert conn_res.get_json()["ok"] is True

    # 4. 使用模型结合 endpoint_spec 上下文生成用例 (engine_used == "llm")
    gen_resp = client.post(
        "/api/ai/generate",
        headers=_auth_hdr(tok),
        json={
            "project_id": 1,
            "model_id": mid,
            "module": "商品管理",
            "requirement": "创建商品接口 POST /api/v1/items",
            "endpoint_spec": {
                "method": "POST",
                "endpoint": "/api/v1/items",
                "schema": {"type": "object", "properties": {"name": {"type": "string"}}},
                "response_schema": {"type": "object", "required": ["id", "name"]},
            },
        },
    )
    assert gen_resp.status_code == 200
    gen_data = gen_resp.get_json()
    assert gen_data["engine_used"] == "llm"
    assert len(gen_data["cases"]) >= 1

    # 5. 对真实失败用例使用 Mock LLM 诊断 (engine_mode == "llm")
    env_local = client.post(
        "/api/environments",
        headers=_auth_hdr(tok),
        json={"project_id": 1, "name": "靶场外链", "base_url": local_target_server},
    ).get_json()["environment"]
    client.post(
        "/api/cases",
        headers=_auth_hdr(tok),
        json={
            "project_id": 1,
            "module": "故障测试",
            "title": "触发500堆栈",
            "method": "GET",
            "endpoint": "/api/v1/boom",
            "expected_status": 200,
        },
    )
    fail_run = client.post(
        "/api/runner/execute",
        headers=_auth_hdr(tok),
        json={"project_id": 1, "env_id": env_local["id"], "module": "故障测试"},
    ).get_json()
    diag_llm = client.post(
        "/api/ai/diagnose",
        headers=_auth_hdr(tok),
        json={"run_id": fail_run["run"]["id"], "model_id": mid},
    )
    assert diag_llm.status_code == 200
    assert diag_llm.get_json()["defects"][0]["engine_mode"] == "llm"

    # 6. 当上游模型返回 500 时，自动降级为 local 且报错信息严禁包含明文 API Key
    llm_state["mode"] = "error_500"
    fallback_gen = client.post(
        "/api/ai/generate",
        headers=_auth_hdr(tok),
        json={"project_id": 1, "model_id": mid, "requirement": "测试降级能力", "module": "降级"},
    )
    assert fallback_gen.status_code == 200
    fb_body = fallback_gen.get_json()
    assert fb_body["engine_used"] == "local"
    assert raw_secret not in json.dumps(fb_body)

    # 7. 全局 settings 密钥保存、脱敏与占位符保护
    sys_secret = "sk-system-secret-abcdef1234"
    s1 = client.post(
        "/api/settings",
        headers=_auth_hdr(tok),
        json={"ai_mode": "llm", "llm_base_url": llm_url, "llm_model": "mock-gpt", "llm_api_key": sys_secret},
    )
    assert s1.status_code == 200
    assert sys_secret not in s1.get_data(as_text=True)
    assert s1.get_json()["settings"]["api_key_masked"] == "sk-****1234"

    # 提交 "****" 和 "" 均不得覆盖存储的密钥
    s2 = client.post("/api/settings", headers=_auth_hdr(tok), json={"llm_api_key": "sk-****1234"})
    assert s2.status_code == 200
    assert s2.get_json()["settings"]["has_api_key"] is True
    s3 = client.post("/api/settings", headers=_auth_hdr(tok), json={"llm_api_key": ""})
    assert s3.status_code == 200
    assert s3.get_json()["settings"]["has_api_key"] is True

    import db
    assert db.get_setting("llm_api_key") == sys_secret

    # GET /api/settings, /api/models, /api/environments, /api/backup/export 均严禁出现明文密钥
    for url in ("/api/settings", "/api/models", "/api/environments?project_id=1", "/api/backup/export"):
        resp = client.get(url, headers=_auth_hdr(tok))
        assert resp.status_code == 200
        text = resp.get_data(as_text=True)
        assert raw_secret not in text
        assert sys_secret not in text

    # 8. 删除模型
    del_m = client.delete(f"/api/models/{mid}", headers=_auth_hdr(tok))
    assert del_m.status_code == 200


@pytest.mark.parametrize("case_input,expected_sev,expected_keyword", [
    (
        {
            "method": "GET",
            "endpoint": "/api/v1/boom",
            "actual_status": 500,
            "expected_status": 200,
            "response_json": "Traceback (most recent call last):\nKeyError: 'uid'",
            "failure_reason": "状态码不符：预期 HTTP 200，实际返回 HTTP 500",
        },
        "P0",
        "5xx",
    ),
    (
        {
            "method": "GET",
            "endpoint": "/api/v1/slow",
            "actual_status": 0,
            "expected_status": 200,
            "error_log": "请求执行异常：ReadTimeout: timed out",
            "failure_reason": "请求执行异常：ReadTimeout: timed out",
        },
        "P1",
        "Timeout",
    ),
    (
        {
            "method": "GET",
            "endpoint": "http://127.0.0.1:59998/ping",
            "actual_status": 0,
            "expected_status": 200,
            "error_log": "请求执行异常：ConnectionRefusedError",
            "failure_reason": "连接失败",
        },
        "P0",
        "Connection",
    ),
    (
        {
            "method": "GET",
            "endpoint": "/api/v1/items",
            "actual_status": 200,
            "expected_status": 200,
            "assertion_details_json": json.dumps([
                {"type": "schema", "path": "$", "expected": {"required_fields": ["id"]}, "actual": "dict", "passed": False}
            ]),
            "failure_reason": "Schema '$' 校验失败：缺少必填字段 id",
        },
        "P1",
        "Schema",
    ),
])
def test_r3_local_diagnose_context_and_decrypt_invalid_token(env_ctx, case_input, expected_sev, expected_keyword):
    import ai_engine
    import security

    diag = ai_engine.diagnose_failure(case_input)
    assert diag["engine_mode"] == "local"
    assert diag["severity"] == expected_sev
    assert expected_keyword.lower() in (diag["bug_type"] + diag["title"]).lower()

    # InvalidToken 容错检查：绝对不能抛出异常
    assert security.decrypt_secret("not-a-valid-fernet-token!!!") == ""
    assert security.decrypt_secret("") == ""


# ---------------------------------------------------------------------------
# R4: Async Runner, Scheduler, Webhook, CLI, Universal Reports
# ---------------------------------------------------------------------------


def test_r4_async_runner_and_multi_format_reports(env_ctx, local_target_server):
    client = env_ctx["client"]
    tok = env_ctx["admin_token"]

    env_id = client.post(
        "/api/environments",
        headers=_auth_hdr(tok),
        json={"project_id": 1, "name": "异步测试环境", "base_url": local_target_server},
    ).get_json()["environment"]["id"]

    client.post(
        "/api/cases/batch-save",
        headers=_auth_hdr(tok),
        json={
            "project_id": 1,
            "cases": [
                {"module": "异步", "title": "正常列表", "method": "GET", "endpoint": "/api/v1/items", "expected_status": 200},
                {"module": "异步", "title": "异常500", "method": "GET", "endpoint": "/api/v1/boom", "expected_status": 200},
            ],
        },
    )

    async_resp = client.post(
        "/api/runner/execute",
        headers=_auth_hdr(tok),
        json={"project_id": 1, "env_id": env_id, "async": True, "concurrency": 2},
    )
    assert async_resp.status_code == 202
    run_id = async_resp.get_json()["run_id"]

    status_data = _poll_run_until_done(client, tok, run_id)
    assert status_data["status"] == "completed"
    assert status_data["progress_done"] == status_data["progress_total"] == 2
    assert status_data["run"]["failed"] == 1

    # 诊断生成缺陷以便报告包含缺陷明细
    diag = client.post("/api/ai/diagnose", headers=_auth_hdr(tok), json={"run_id": run_id})
    assert diag.status_code == 200

    # 验证 4 种格式报告 + ?token= 查询鉴权
    html_r = client.get(f"/api/export/report/{run_id}.html?token={tok}")
    assert html_r.status_code == 200
    assert "TestMind AI 自动化测试质量报告" in html_r.get_data(as_text=True)

    json_r = client.get(f"/api/export/report/{run_id}.json", headers=_auth_hdr(tok))
    assert json_r.status_code == 200
    jdata = json.loads(json_r.get_data(as_text=True))
    assert jdata["summary"]["total"] == 2
    assert jdata["summary"]["failed"] == 1
    assert len(jdata["results"]) == 2
    assert len(jdata["defects"]) == 1

    md_r = client.get(f"/api/export/report/{run_id}.md", headers=_auth_hdr(tok))
    assert md_r.status_code == 200
    md_text = md_r.get_data(as_text=True)
    assert "# TestMind AI 自动化测试质量报告" in md_text
    assert "BUG-001" in md_text

    xlsx_r = client.get(f"/api/export/report/{run_id}.xlsx?token={tok}")
    assert xlsx_r.status_code == 200
    wb = load_workbook(io.BytesIO(xlsx_r.data))
    assert wb.sheetnames == ["执行概览", "执行明细", "缺陷诊断"]
    assert wb["执行明细"].max_row == 3
    assert wb["缺陷诊断"].max_row == 2


def test_r4_scheduler_and_webhook(env_ctx, local_target_server):
    import scheduler_service

    client = env_ctx["client"]
    tok = env_ctx["admin_token"]
    flask_app = env_ctx["app"]

    # TESTING=True 下禁止自动启动后台调度线程
    assert scheduler_service.is_scheduler_running() is False

    env_id = client.post(
        "/api/environments",
        headers=_auth_hdr(tok),
        json={"project_id": 1, "name": "CI靶场", "base_url": local_target_server},
    ).get_json()["environment"]["id"]
    client.post(
        "/api/cases",
        headers=_auth_hdr(tok),
        json={"project_id": 1, "module": "冒烟", "title": "健康接口", "method": "GET", "endpoint": "/api/v1/items", "expected_status": 200},
    )

    # 非法 Cron 返回 400
    bad_sched = client.post(
        "/api/schedules",
        headers=_auth_hdr(tok),
        json={"project_id": 1, "name": "坏Cron", "schedule_type": "cron", "cron_expr": "bad cron expr"},
    )
    assert bad_sched.status_code == 400

    # 创建 interval 与 5 段 cron 调度
    s_int = client.post(
        "/api/schedules",
        headers=_auth_hdr(tok),
        json={"project_id": 1, "env_id": env_id, "name": "每分钟巡检", "schedule_type": "interval", "interval_seconds": 60},
    )
    assert s_int.status_code == 201
    sched_id = s_int.get_json()["schedule"]["id"]

    s_cron = client.post(
        "/api/schedules",
        headers=_auth_hdr(tok),
        json={"project_id": 1, "env_id": env_id, "name": "5段Cron", "schedule_type": "cron", "cron_expr": "*/15 * * * *"},
    )
    assert s_cron.status_code == 201

    # 手动触发调度
    trig = client.post(f"/api/schedules/{sched_id}/trigger", headers=_auth_hdr(tok))
    assert trig.status_code == 200
    assert trig.get_json()["run"]["trigger_type"] == "schedule"

    # 模拟到期自动扫描触发
    future_dt = datetime.now() + timedelta(minutes=20)
    executed = scheduler_service.process_due_schedules(flask_app, now=future_dt)
    assert len(executed) >= 1

    # Webhook 创建、列表脱敏、有效/无效 Token 触发
    wh_resp = client.post(
        "/api/webhooks",
        headers=_auth_hdr(tok),
        json={"project_id": 1, "env_id": env_id, "name": "GitLab CI Hook"},
    )
    assert wh_resp.status_code == 201
    wh_body = wh_resp.get_json()
    raw_wh_token = wh_body["token"]
    assert raw_wh_token.startswith("tm_wh_")

    wh_list = client.get("/api/webhooks?project_id=1", headers=_auth_hdr(tok)).get_json()["webhooks"]
    assert len(wh_list) == 1
    assert wh_list[0]["token_prefix"] == raw_wh_token[:10]
    assert raw_wh_token not in json.dumps(wh_list)
    assert "token_hash" not in wh_list[0]

    # 无效 Token 返回 401
    assert client.post("/api/webhooks/trigger/tm_wh_invalid_token_xyz").status_code == 401

    # 有效 Token 无需 JWT 即可触发测试
    wh_trig = client.post(f"/api/webhooks/trigger/{raw_wh_token}", json={})
    assert wh_trig.status_code == 200
    wh_trig_data = wh_trig.get_json()
    assert wh_trig_data["run"]["trigger_type"] == "webhook"
    assert wh_trig_data["pass_rate"] == 100.0


def test_r4_cli_import_run_and_export(env_ctx, tmp_path):
    import cli

    spec_file = tmp_path / "cli_api.json"
    spec_file.write_text(
        json.dumps({
            "openapi": "3.0.0",
            "info": {"title": "CLI Spec", "version": "1.0"},
            "paths": {
                "/sut/api/orders/list": {
                    "get": {
                        "tags": ["CLI订单"],
                        "summary": "正常分页查询",
                        "responses": {"200": {"description": "ok"}},
                    }
                }
            },
        }),
        encoding="utf-8",
    )

    rc_imp = cli.main(["import-spec", "--project", "PRJ-001", "--file", str(spec_file)])
    assert rc_imp == 0

    out_json = tmp_path / "cli_report.json"
    rc_pass = cli.main([
        "run",
        "--project", "PRJ-001",
        "--module", "CLI订单",
        "--format", "json",
        "--output", str(out_json),
        "--fail-on-error",
    ])
    assert rc_pass == 0
    report_obj = json.loads(out_json.read_text(encoding="utf-8"))
    assert report_obj["summary"]["failed"] == 0
    run_id = report_obj["run"]["id"]

    # 写入一条必定失败的用例验证 --fail-on-error 返回 1
    client = env_ctx["client"]
    tok = env_ctx["admin_token"]
    client.post(
        "/api/cases",
        headers=_auth_hdr(tok),
        json={"project_id": 1, "module": "CLI失败", "title": "必败用例", "method": "GET", "endpoint": "/sut/api/orders/list?page=1&page_size=0", "expected_status": 400},
    )
    rc_fail = cli.main([
        "run",
        "--project", "PRJ-001",
        "--module", "CLI失败",
        "--fail-on-error",
    ])
    assert rc_fail == 1

    out_xlsx = tmp_path / "cli_report.xlsx"
    rc_exp = cli.main(["export-report", "--run-id", str(run_id), "--format", "xlsx", "--output", str(out_xlsx)])
    assert rc_exp == 0
    assert out_xlsx.is_file()
    assert load_workbook(out_xlsx).sheetnames == ["执行概览", "执行明细", "缺陷诊断"]


# ---------------------------------------------------------------------------
# R5: Auth, RBAC Matrix, Cross-Project Isolation, Audit Logs, Backup/Migration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/auth/me"),
    ("GET", "/api/users"),
    ("GET", "/api/projects"),
    ("POST", "/api/projects"),
    ("GET", "/api/environments"),
    ("GET", "/api/presets"),
    ("GET", "/api/dashboard"),
    ("GET", "/api/cases"),
    ("POST", "/api/import/spec"),
    ("POST", "/api/runner/execute"),
    ("GET", "/api/runs"),
    ("POST", "/api/ai/generate"),
    ("POST", "/api/ai/diagnose"),
    ("GET", "/api/defects"),
    ("GET", "/api/schedules"),
    ("GET", "/api/webhooks"),
    ("GET", "/api/models"),
    ("GET", "/api/settings"),
    ("GET", "/api/export/cases.xlsx"),
    ("GET", "/api/export/cases.md"),
    ("GET", "/api/export/report/1.html"),
    ("GET", "/api/export/report/1.json"),
    ("GET", "/api/export/report/1.md"),
    ("GET", "/api/export/report/1.xlsx"),
    ("GET", "/api/audit-logs"),
    ("GET", "/api/backup/export"),
    ("POST", "/api/backup/import"),
    ("POST", "/api/demo/reset"),
])
def test_r5_unauthenticated_returns_401(env_ctx, method, path):
    client = env_ctx["client"]
    resp = client.open(path, method=method)
    assert resp.status_code == 401


def test_r5_rbac_isolation_user_lifecycle_and_audit_logs(env_ctx):
    client = env_ctx["client"]
    admin_tok = env_ctx["admin_token"]
    admin_id = env_ctx["admin_user"]["id"]

    # 1. 后续用户注册试图传 role="admin" 必须被强制降为 member
    reg_m1 = _register_user(client, "member_alice", "Pass123456", role="admin")
    assert reg_m1.status_code == 201
    m1_user = reg_m1.get_json()["user"]
    m1_tok = reg_m1.get_json()["token"]
    assert m1_user["role"] == "member"

    # 注册第二个普通成员（无任何项目成员资格）
    reg_outsider = _register_user(client, "outsider_bob", "Pass123456")
    assert reg_outsider.status_code == 201
    outsider_tok = reg_outsider.get_json()["token"]

    # 管理员创建全局 viewer 账号
    v_resp = client.post(
        "/api/users",
        headers=_auth_hdr(admin_tok),
        json={"username": "viewer_carol", "password": "Pass123456", "role": "viewer"},
    )
    assert v_resp.status_code == 201
    viewer_id = v_resp.get_json()["user"]["id"]
    viewer_tok = _login_user(client, "viewer_carol").get_json()["token"]

    # 2. 最后活跃管理员保护：禁止降级、禁用或删除
    assert client.put(f"/api/users/{admin_id}", headers=_auth_hdr(admin_tok), json={"role": "member"}).status_code == 400
    assert client.put(f"/api/users/{admin_id}", headers=_auth_hdr(admin_tok), json={"is_active": 0}).status_code == 400
    assert client.delete(f"/api/users/{admin_id}", headers=_auth_hdr(admin_tok)).status_code == 400

    # 3. member_alice 创建项目 PRJ-002（自动成为该项目 admin）并把 viewer_carol 加为项目 member（应被全局 viewer 锁定只读）
    p2_resp = client.post("/api/projects", headers=_auth_hdr(m1_tok), json={"name": "Alice专属项目"})
    assert p2_resp.status_code == 201
    pid2 = p2_resp.get_json()["project"]["id"]
    assert client.post(
        f"/api/projects/{pid2}/members",
        headers=_auth_hdr(m1_tok),
        json={"user_id": viewer_id, "role": "member"},
    ).status_code == 201

    # Alice 在 PRJ-002 写入用例并跑一次测试产生 run_id / defect
    c_resp = client.post(
        "/api/cases",
        headers=_auth_hdr(m1_tok),
        json={"project_id": pid2, "module": "鉴权", "title": "Alice用例", "method": "GET", "endpoint": "/sut/api/orders/list?page=1&page_size=0", "expected_status": 400},
    )
    assert c_resp.status_code == 201
    case_id = c_resp.get_json()["case"]["id"]
    run_id = client.post("/api/runner/execute", headers=_auth_hdr(m1_tok), json={"project_id": pid2}).get_json()["run"]["id"]
    defect_id = client.post("/api/ai/diagnose", headers=_auth_hdr(m1_tok), json={"run_id": run_id}).get_json()["defects"][0]["id"]

    # 4. 非成员 outsider_bob 越权访问 PRJ-002 及资源 ID 必须全部 403，且无项目成员资格调用 /api/dashboard 不回退 project_id=1
    assert client.get("/api/dashboard", headers=_auth_hdr(outsider_tok)).get_json()["project_id"] is None
    for method, url in [
        ("GET", f"/api/dashboard?project_id={pid2}"),
        ("GET", f"/api/cases?project_id={pid2}"),
        ("GET", f"/api/runs?project_id={pid2}"),
        ("GET", f"/api/runs/{run_id}"),
        ("GET", f"/api/runs/{run_id}/status"),
        ("GET", f"/api/defects?project_id={pid2}"),
        ("GET", f"/api/environments?project_id={pid2}"),
        ("GET", f"/api/models?project_id={pid2}"),
        ("GET", f"/api/export/cases.xlsx?project_id={pid2}"),
        ("GET", f"/api/export/report/{run_id}.json"),
        ("PUT", f"/api/cases/{case_id}"),
        ("PUT", f"/api/defects/{defect_id}"),
    ]:
        r = client.open(url, method=method, headers=_auth_hdr(outsider_tok), json={})
        assert r.status_code == 403, f"非成员越权未拦截: {method} {url} -> {r.status_code}"

    # 5. 全局 viewer（即便项目成员表为 member）在 PRJ-002 仅可读、所有写操作必须 403
    assert client.get(f"/api/dashboard?project_id={pid2}", headers=_auth_hdr(viewer_tok)).status_code == 200
    for method, url, payload in [
        ("POST", "/api/projects", {"name": "Viewer禁止建项目"}),
        ("POST", "/api/environments", {"project_id": pid2, "name": "v-env"}),
        ("POST", "/api/cases", {"project_id": pid2, "title": "x"}),
        ("PUT", f"/api/cases/{case_id}", {"title": "hack"}),
        ("DELETE", f"/api/cases/{case_id}", None),
        ("POST", "/api/import/spec", {"project_id": pid2, "content": "{}"}),
        ("POST", "/api/runner/execute", {"project_id": pid2}),
        ("POST", "/api/ai/diagnose", {"run_id": run_id}),
        ("PUT", f"/api/defects/{defect_id}", {"status": "verified"}),
        ("POST", "/api/schedules", {"project_id": pid2, "name": "v-sched"}),
        ("POST", "/api/webhooks", {"project_id": pid2, "name": "v-hook"}),
    ]:
        r = client.open(url, method=method, headers=_auth_hdr(viewer_tok), json=payload)
        assert r.status_code == 403, f"Viewer写操作未拦截: {method} {url} -> {r.status_code}"

    # 6. member_alice 禁止执行系统管理接口（users, audit-logs, settings POST, backup, demo/reset, 全局模型）
    for method, url, payload in [
        ("GET", "/api/users", None),
        ("GET", "/api/audit-logs", None),
        ("POST", "/api/settings", {"sut_version": "v1.1"}),
        ("POST", "/api/settings/test-llm", {}),
        ("GET", "/api/backup/export", None),
        ("POST", "/api/backup/import", {}),
        ("POST", "/api/demo/reset", None),
        ("POST", "/api/models", {"name": "g", "base_url": "http://127.0.0.1", "model_name": "m"}),
    ]:
        r = client.open(url, method=method, headers=_auth_hdr(m1_tok), json=payload)
        assert r.status_code == 403, f"Member系统管理越权未拦截: {method} {url} -> {r.status_code}"

    # 7. 禁用 outsider_bob：已有 JWT 立即返回 401，重新登录返回 403
    bob_id = reg_outsider.get_json()["user"]["id"]
    assert client.put(f"/api/users/{bob_id}", headers=_auth_hdr(admin_tok), json={"is_active": 0}).status_code == 200
    assert client.get("/api/auth/me", headers=_auth_hdr(outsider_tok)).status_code == 401
    assert _login_user(client, "outsider_bob").status_code == 403

    # 8. 审计日志验证与过滤
    logs_resp = client.get(f"/api/audit-logs?project_id={pid2}&action=case.create", headers=_auth_hdr(admin_tok))
    assert logs_resp.status_code == 200
    logs_data = logs_resp.get_json()
    assert logs_data["total"] >= 1
    assert all(log["action"] == "case.create" and log["project_id"] == pid2 for log in logs_data["logs"])


def test_r5_backup_export_corrupt_rollback_and_atomic_restore(tmp_path, monkeypatch):
    # 实例 1：创建数据并导出备份
    _, c1, runner1, _ = _build_env_app(tmp_path, monkeypatch, "source.db")
    reg1 = _register_user(c1, "backup_admin", "AdminPass123")
    tok1 = reg1.get_json()["token"]
    try:
        p = c1.post("/api/projects", headers=_auth_hdr(tok1), json={"name": "备份源项目"}).get_json()["project"]
        c1.post(
            "/api/environments",
            headers=_auth_hdr(tok1),
            json={
                "project_id": p["id"],
                "name": "加密环境",
                "base_url": "http://127.0.0.1:9",
                "auth_type": "bearer",
                "auth_config": {"token": "env_secret_restore_777"},
            },
        )
        c1.post(
            "/api/cases",
            headers=_auth_hdr(tok1),
            json={"project_id": p["id"], "module": "恢复模块", "title": "恢复用例1", "method": "GET", "endpoint": "/ping", "expected_status": 200},
        )
        c1.post("/api/settings", headers=_auth_hdr(tok1), json={"llm_api_key": "sk-backup-secret-123456"})

        exp_resp = c1.get("/api/backup/export", headers=_auth_hdr(tok1))
        assert exp_resp.status_code == 200
        exp_text = exp_resp.get_data(as_text=True)
        assert "env_secret_restore_777" not in exp_text
        assert "sk-backup-secret-123456" not in exp_text
        backup_bundle = json.loads(exp_text)
    finally:
        runner1.wait_for_pending_runs(timeout=10.0)

    # 实例 2：全新空库测试损坏包 400 回滚 + 合法包原子恢复
    _, c2, runner2, _ = _build_env_app(tmp_path, monkeypatch, "target_empty.db")
    reg2 = _register_user(c2, "temp_admin", "TempPass123")
    tok2 = reg2.get_json()["token"]
    try:
        # 损坏备份校验返回 400 且保留现有数据
        bad1 = c2.post("/api/backup/import", headers=_auth_hdr(tok2), json={"schema_version": 999, "tables": {}})
        assert bad1.status_code == 400
        assert len(c2.get("/api/users", headers=_auth_hdr(tok2)).get_json()["users"]) == 1

        corrupt_bundle = json.loads(json.dumps(backup_bundle))
        corrupt_bundle["tables"]["test_cases"][0].pop("case_code")
        bad2 = c2.post("/api/backup/import", headers=_auth_hdr(tok2), json=corrupt_bundle)
        assert bad2.status_code == 400
        assert c2.get("/api/users", headers=_auth_hdr(tok2)).get_json()["users"][0]["username"] == "temp_admin"

        # 导入合法备份包
        ok_imp = c2.post("/api/backup/import", headers=_auth_hdr(tok2), json=backup_bundle)
        assert ok_imp.status_code == 200
        assert ok_imp.get_json()["restored_counts"]["projects"] >= 2

        # 原管理员账号与密码哈希已恢复，可直接登录并读取恢复后的项目与用例
        login1 = _login_user(c2, "backup_admin", "AdminPass123")
        assert login1.status_code == 200
        restored_tok = login1.get_json()["token"]
        projects = c2.get("/api/projects", headers=_auth_hdr(restored_tok)).get_json()["projects"]
        p_restored = next(x for x in projects if x["name"] == "备份源项目")
        cases = c2.get(f"/api/cases?project_id={p_restored['id']}", headers=_auth_hdr(restored_tok)).get_json()["cases"]
        assert len(cases) == 1 and cases[0]["title"] == "恢复用例1"

        # 审计日志在恢复事务后写入了 backup.import
        logs = c2.get("/api/audit-logs?action=backup.import", headers=_auth_hdr(restored_tok)).get_json()["logs"]
        assert len(logs) >= 1
    finally:
        runner2.wait_for_pending_runs(timeout=10.0)


# ---------------------------------------------------------------------------
# R6: Fresh Empty DB & Legacy DB Auto-Migration Full E2E Lifecycle
# ---------------------------------------------------------------------------


def test_r6_fresh_empty_db_full_e2e_lifecycle(tmp_path, monkeypatch, local_target_server):
    # 1. 全新空库自动初始化表结构，无需手工建表
    _, client, runner, db_file = _build_env_app(tmp_path, monkeypatch, "fresh_e2e.db")
    try:
        with sqlite3.connect(db_file) as conn:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
        assert len(tables) == 14

        # 2. 首次启动引导状态 needs_setup=True -> 注册首个管理员 -> needs_setup=False
        assert client.get("/api/auth/bootstrap-status").get_json()["needs_setup"] is True
        reg = _register_user(client, "solo_dev", "SoloPass123")
        assert reg.status_code == 201
        tok = reg.get_json()["token"]
        assert client.get("/api/auth/bootstrap-status").get_json()["needs_setup"] is False

        # 3. 引导创建项目 -> 配置环境
        prj = client.post("/api/projects", headers=_auth_hdr(tok), json={"name": "个人日常项目"}).get_json()["project"]
        pid = prj["id"]
        env = client.post(
            "/api/environments",
            headers=_auth_hdr(tok),
            json={"project_id": pid, "name": "本地服务", "base_url": local_target_server, "is_default": True},
        ).get_json()["environment"]

        # 4. 导入 OpenAPI 文档（含正常接口与必败 500 接口）
        openapi_doc = json.dumps({
            "openapi": "3.0.1",
            "info": {"title": "E2E API", "version": "1.0"},
            "paths": {
                "/api/v1/items": {"get": {"tags": ["商品"], "summary": "列表查询", "responses": {"200": {"description": "ok"}}}},
                "/api/v1/boom": {"get": {"tags": ["商品"], "summary": "异常接口", "responses": {"200": {"description": "ok"}}}},
            },
        })
        imp = client.post(
            "/api/import/spec",
            headers=_auth_hdr(tok),
            json={"project_id": pid, "content": openapi_doc, "auto_save": True},
        )
        assert imp.status_code == 200
        assert imp.get_json()["saved_count"] == 2

        # 5. 异步执行测试 -> 轮询完成 -> AI 缺陷诊断
        run_202 = client.post(
            "/api/runner/execute",
            headers=_auth_hdr(tok),
            json={"project_id": pid, "env_id": env["id"], "async": True},
        )
        assert run_202.status_code == 202
        run_id = run_202.get_json()["run_id"]
        done = _poll_run_until_done(client, tok, run_id)
        assert done["run"]["passed"] == 1
        assert done["run"]["failed"] == 1

        diag = client.post("/api/ai/diagnose", headers=_auth_hdr(tok), json={"run_id": run_id})
        assert diag.status_code == 200
        assert diag.get_json()["diagnosed_count"] == 1

        # 6. 导出全套通用报告 (HTML / JSON / MD / XLSX)
        for ext in ("html", "json", "md", "xlsx"):
            r = client.get(f"/api/export/report/{run_id}.{ext}", headers=_auth_hdr(tok))
            assert r.status_code == 200
            assert len(r.data) > 50

        # 7. 导出备份并在第二个空库恢复验证
        bundle = json.loads(client.get("/api/backup/export", headers=_auth_hdr(tok)).get_data(as_text=True))
    finally:
        runner.wait_for_pending_runs(timeout=10.0)

    _, client2, runner2, _ = _build_env_app(tmp_path, monkeypatch, "second_empty.db")
    try:
        tok2 = _register_user(client2, "bootstrap_tmp", "TmpPass123").get_json()["token"]
        assert client2.post("/api/backup/import", headers=_auth_hdr(tok2), json=bundle).status_code == 200
        solo_tok = _login_user(client2, "solo_dev", "SoloPass123").get_json()["token"]
        dash = client2.get(f"/api/dashboard?project_id={pid}", headers=_auth_hdr(solo_tok)).get_json()
        assert dash["kpis"]["total_cases"] == 2
        assert dash["kpis"]["open_defects"] == 1
    finally:
        runner2.wait_for_pending_runs(timeout=10.0)


def test_r6_legacy_db_zero_manual_migration(tmp_path, monkeypatch):
    """验证旧版数据库（无 project_id 与新增列）无需人工 SQL 即可自动迁移与回填。"""
    legacy_db = tmp_path / "legacy_v1.db"
    with sqlite3.connect(legacy_db) as conn:
        conn.executescript(
            """
            CREATE TABLE requirements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                module TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE test_cases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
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
                created_at TEXT NOT NULL
            );
            CREATE TABLE test_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_code TEXT NOT NULL,
                sut_version TEXT NOT NULL,
                module TEXT NOT NULL,
                total INTEGER NOT NULL,
                passed INTEGER NOT NULL,
                failed INTEGER NOT NULL,
                pass_rate REAL NOT NULL,
                duration_ms REAL NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE run_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                case_id INTEGER,
                case_code TEXT NOT NULL,
                case_title TEXT NOT NULL,
                category TEXT NOT NULL,
                priority TEXT NOT NULL,
                method TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                request_json TEXT NOT NULL,
                actual_status INTEGER NOT NULL,
                expected_status INTEGER NOT NULL DEFAULT 200,
                response_json TEXT NOT NULL,
                passed INTEGER NOT NULL,
                failure_reason TEXT NOT NULL DEFAULT '',
                latency_ms REAL NOT NULL
            );
            CREATE TABLE defects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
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
                created_at TEXT NOT NULL
            );
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

            INSERT INTO test_cases (case_code, module, title, category, priority, method, endpoint, payload_json, expected_status, created_at)
            VALUES ('TC-001', '旧模块', '旧版用例', '等价类划分', 'P0', 'GET', '/sut/api/orders/list?page=1&page_size=5', '{}', 200, '2026-01-01 00:00:00');
            INSERT INTO test_runs (run_code, sut_version, module, total, passed, failed, pass_rate, duration_ms, created_at)
            VALUES ('RUN-001', 'v1.0', '旧模块', 1, 1, 0, 100.0, 10.5, '2026-01-01 00:01:00');
            INSERT INTO settings (key, value) VALUES ('sut_version', 'v1.0'), ('db_initialized', '1');
            """
        )

    _, client, runner, _ = _build_env_app(tmp_path, monkeypatch, "legacy_v1.db")
    try:
        tok = _register_user(client, "migrated_admin", "AdminPass123").get_json()["token"]
        cases = client.get("/api/cases?project_id=1", headers=_auth_hdr(tok)).get_json()["cases"]
        assert len(cases) == 1
        assert cases[0]["case_code"] == "TC-001"
        assert cases[0]["project_id"] == 1

        runs = client.get("/api/runs?project_id=1", headers=_auth_hdr(tok)).get_json()["runs"]
        assert len(runs) == 1
        assert runs[0]["status"] == "completed"
        assert runs[0]["progress_done"] == 1
        assert runs[0]["env_id"] == 1
    finally:
        runner.wait_for_pending_runs(timeout=10.0)


def test_r6_ui_smoke_and_slides_sut_intact(env_ctx):
    """验证升级版前端入口、静态资源离线无外网依赖，以及 slides/靶场保持完整可用。"""
    client = env_ctx["client"]

    index_resp = client.get("/")
    assert index_resp.status_code == 200
    html_text = index_resp.get_data(as_text=True)
    for anchor in ("authModal", "topProjectSelect", "topEnvSelect", "onboardingChecklist"):
        assert anchor in html_text
    assert "https://cdn." not in html_text
    assert "fonts.googleapis.com" not in html_text

    app_js = client.get("/static/app.js")
    assert app_js.status_code == 200
    assert "https://cdn." not in app_js.get_data(as_text=True)

    styles_css = client.get("/static/styles.css")
    assert styles_css.status_code == 200
    assert "fonts.googleapis.com" not in styles_css.get_data(as_text=True)

    slides_resp = client.get("/slides")
    assert slides_resp.status_code == 200
    assert slides_resp.get_data(as_text=True).count('class="slide ') == 8

    # 验证内置靶场公开接口在 v1.0 下仍正常响应
    sut_resp = client.get("/sut/api/orders/list?page=1&page_size=2")
    assert sut_resp.status_code == 200


# ---------------------------------------------------------------------------
# Gate 2 Regression Tests: IDOR, Input Validation, Secret Redaction & XSS Hardening
# ---------------------------------------------------------------------------


def test_gate2_cross_project_batch_save_idor_and_db_override(env_ctx):
    import db

    client = env_ctx["client"]
    admin_tok = env_ctx["admin_token"]

    # 注册普通成员并在项目 2 赋予写权限，其在项目 1 无任何权限
    reg_m = _register_user(client, "p2_member", "Pass123456")
    assert reg_m.status_code == 201
    m_tok = reg_m.get_json()["token"]

    p2_resp = client.post("/api/projects", headers=_auth_hdr(m_tok), json={"name": "隔离测试项目2"})
    assert p2_resp.status_code == 201
    pid2 = p2_resp.get_json()["project"]["id"]

    before_p1 = client.get("/api/cases?project_id=1", headers=_auth_hdr(admin_tok)).get_json()["cases"]

    # 1. API 层：Project 2 成员在 batch-save 中试图夹带 cases[0].project_id = 1 必须返回 403
    idor_resp = client.post(
        "/api/cases/batch-save",
        headers=_auth_hdr(m_tok),
        json={
            "project_id": pid2,
            "cases": [
                {
                    "project_id": 1,
                    "module": "越权测试",
                    "title": "试图写入项目1",
                    "method": "GET",
                    "endpoint": "/ping",
                    "expected_status": 200,
                }
            ],
        },
    )
    assert idor_resp.status_code == 403

    after_p1 = client.get("/api/cases?project_id=1", headers=_auth_hdr(admin_tok)).get_json()["cases"]
    assert len(after_p1) == len(before_p1)

    # 2. 数据层：db.save_cases_batch(..., project_id=pid2) 必须强制忽略单条用例内部的 project_id
    saved = db.save_cases_batch(
        [
            {
                "project_id": 1,
                "module": "数据层隔离",
                "title": "内部project_id应被忽略",
                "method": "GET",
                "endpoint": "/ping",
                "expected_status": 200,
            }
        ],
        project_id=pid2,
    )
    assert len(saved) == 1
    assert saved[0]["project_id"] == pid2
    assert len(client.get("/api/cases?project_id=1", headers=_auth_hdr(admin_tok)).get_json()["cases"]) == len(before_p1)


def test_gate2_non_integer_inputs_return_400(env_ctx):
    client = env_ctx["client"]
    tok = env_ctx["admin_token"]

    # 先创建一条有效用例以便测试 PUT /api/cases/<id>
    c_resp = client.post(
        "/api/cases",
        headers=_auth_hdr(tok),
        json={"project_id": 1, "module": "校验", "title": "有效用例", "method": "GET", "endpoint": "/ping", "expected_status": 200},
    )
    assert c_resp.status_code == 201
    case_id = c_resp.get_json()["case"]["id"]

    bad_requests = [
        ("GET", "/api/audit-logs?page=abc", None),
        ("POST", "/api/webhooks", {"project_id": 1, "name": "bad-wh", "concurrency": "abc"}),
        ("POST", "/api/cases", {"project_id": 1, "title": "bad-status", "expected_status": "abc"}),
        ("POST", "/api/cases", {"project_id": 1, "title": "bad-timeout", "timeout_ms": "bad"}),
        ("PUT", f"/api/cases/{case_id}", {"expected_status": "abc"}),
        ("PUT", f"/api/cases/{case_id}", {"timeout_ms": "bad"}),
        ("POST", "/api/runner/execute", {"project_id": 1, "concurrency": "abc"}),
    ]
    for method, url, payload in bad_requests:
        resp = client.open(url, method=method, headers=_auth_hdr(tok), json=payload)
        assert resp.status_code == 400, f"{method} {url} ({payload}) 预期 400，实际 {resp.status_code}"
        assert "error" in resp.get_json()


def test_gate2_redact_text_json_headers_and_app_js_xss_hardening(env_ctx):
    import security

    bearer_json = json.dumps({"Authorization": "Bearer abc"})
    red_bearer = security.redact_text(bearer_json)
    assert '"Bearer ****"' in red_bearer

    basic_json = json.dumps({"Authorization": "Basic dXNlcjpwYXNz"})
    red_basic = security.redact_text(basic_json)
    assert "dXNlcjpwYXNz" not in red_basic
    assert "Basic " in red_basic and "****" in red_basic

    apikey_json = json.dumps({"X-API-Key": "secret1234"})
    red_apikey = security.redact_text(apikey_json)
    assert "secret1234" not in red_apikey
    assert "****" in red_apikey

    # 校验 static/app.js 中 esc() 转义单引号且 priority/severity 类名严格白名单化
    app_js_resp = env_ctx["client"].get("/static/app.js")
    assert app_js_resp.status_code == 200
    app_js_text = app_js_resp.get_data(as_text=True)
    assert "&#39;" in app_js_text
    assert '["p0", "p1", "p2"].includes(rawPri)' in app_js_text
    assert '["p0", "p1", "p2"].includes(rawSev)' in app_js_text



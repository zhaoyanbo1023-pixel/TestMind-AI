# -*- coding: utf-8 -*-
"""TestMind AI 主服务入口（Flask REST API + 静态前端 + 内置被测靶场）。"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request
import webbrowser
from datetime import datetime
from typing import Any

from flask import Flask, Response, jsonify, request, send_from_directory
from flask_cors import CORS

import ai_engine
import backup_service
import db
import report_exporter
import scheduler_service
import security
import spec_importer
import test_runner
from sut_blueprint import reset_sut_state, sut_bp

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

_WSGI_LOCK = threading.RLock()
_WSGI_APP: Flask | None = None


def _client_ip() -> str:
    fwd = request.headers.get("X-Forwarded-For", "").strip()
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote_addr or ""


def _audit(
    action: str,
    *,
    user: dict[str, Any] | None = None,
    project_id: int | None = None,
    resource_type: str = "",
    resource_id: str | int = "",
    detail: dict[str, Any] | str | None = None,
    status_code: int = 200,
) -> None:
    try:
        u = user or security.get_current_user()
        db.write_audit_log(
            action,
            user_id=u.get("id") if u else None,
            username=str(u.get("username", "system")) if u else "system",
            role=str(u.get("role", "")) if u else "",
            project_id=project_id,
            resource_type=resource_type,
            resource_id=str(resource_id or ""),
            detail_json=detail,
            ip_addr=_client_ip(),
            status_code=status_code,
        )
    except Exception:
        pass


def _parse_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    return default


def _parse_int(
    val: Any,
    field_name: str,
    *,
    default: int | None = None,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int | None:
    if val is None or (isinstance(val, str) and val.strip() == ""):
        return default
    if isinstance(val, bool):
        raise ValueError(f"{field_name} 必须为整数")
    try:
        num = int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须为有效整数") from exc
    if min_val is not None and num < min_val:
        raise ValueError(f"{field_name} 不能小于 {min_val}")
    if max_val is not None and num > max_val:
        raise ValueError(f"{field_name} 不能大于 {max_val}")
    return num


def _validate_case_int_fields(case_obj: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(case_obj)
    if "expected_status" in cleaned and cleaned["expected_status"] is not None and str(cleaned["expected_status"]).strip() != "":
        cleaned["expected_status"] = _parse_int(
            cleaned["expected_status"], "expected_status", min_val=0, max_val=999
        )
    if "timeout_ms" in cleaned and cleaned["timeout_ms"] is not None and str(cleaned["timeout_ms"]).strip() != "":
        cleaned["timeout_ms"] = _parse_int(
            cleaned["timeout_ms"], "timeout_ms", min_val=1
        )
    if "sort_order" in cleaned and cleaned["sort_order"] is not None and str(cleaned["sort_order"]).strip() != "":
        cleaned["sort_order"] = _parse_int(cleaned["sort_order"], "sort_order")
    if "req_id" in cleaned and cleaned["req_id"] is not None and str(cleaned["req_id"]).strip() != "":
        cleaned["req_id"] = _parse_int(cleaned["req_id"], "req_id", min_val=1)
    return cleaned


def create_app(enable_scheduler: bool = False) -> Flask:
    app = Flask(
        __name__,
        static_folder=os.path.join(BASE_DIR, "static"),
        static_url_path="/static",
    )
    CORS(app)
    db.init_db()
    app.register_blueprint(sut_bp)

    if enable_scheduler:
        scheduler_service.start_scheduler(app)

    # ------------------------------------------------------------------
    # Public Routes (Static, Health, Auth Bootstrap/Login/Register, Webhook Trigger)
    # ------------------------------------------------------------------

    @app.route("/")
    def index():
        return send_from_directory(app.static_folder, "index.html")

    @app.route("/slides")
    def slides():
        return send_from_directory(app.static_folder, "slides.html")

    @app.route("/api/health")
    def health():
        cfg = db.get_all_settings()
        return jsonify({
            "status": "ok",
            "service": "TestMind AI",
            "sut_version": cfg.get("sut_version", "v1.0"),
            "ai_mode": cfg.get("ai_mode", "local"),
        })

    @app.route("/api/auth/bootstrap-status", methods=["GET"])
    def api_auth_bootstrap_status():
        cnt = db.count_users()
        return jsonify({"needs_setup": cnt == 0, "user_count": cnt})

    @app.route("/api/auth/register", methods=["POST"])
    def api_auth_register():
        body = request.get_json(silent=True) or {}
        username = str(body.get("username", "") or "").strip()
        password = str(body.get("password", "") or "")
        display_name = str(body.get("display_name", "") or "").strip() or username

        if len(username) < 2:
            return jsonify({"error": "用户名长度至少需要 2 个字符"}), 400
        if len(password) < 6:
            return jsonify({"error": "密码长度至少需要 6 位"}), 400
        if db.get_user_by_username(username):
            return jsonify({"error": "用户名已存在"}), 409

        is_first_user = db.count_users() == 0
        assigned_role = "admin" if is_first_user else "member"
        pwd_hash = security.hash_password(password)
        user = db.create_user(
            username=username,
            password_hash=pwd_hash,
            role=assigned_role,
            display_name=display_name,
            is_active=1,
        )
        if is_first_user and db.get_project(1):
            db.upsert_project_member(1, int(user["id"]), role="admin")

        db.update_user_last_login(int(user["id"]))
        user = db.get_user_by_id(int(user["id"])) or user
        token = security.create_access_token(user)
        _audit(
            "auth.register",
            user=user,
            resource_type="user",
            resource_id=str(user["id"]),
            detail={"username": username, "role": assigned_role, "first_user": is_first_user},
            status_code=201,
        )
        return jsonify({"token": token, "user": user}), 201

    @app.route("/api/auth/login", methods=["POST"])
    def api_auth_login():
        body = request.get_json(silent=True) or {}
        username = str(body.get("username", "") or "").strip()
        password = str(body.get("password", "") or "")

        user_row = db.get_user_by_username(username, include_hash=True) if username else None
        if not user_row or not security.verify_password(password, user_row.get("password_hash", "")):
            db.write_audit_log(
                "auth.login",
                username=username or "anonymous",
                resource_type="user",
                detail_json={"success": False, "reason": "invalid_credentials"},
                ip_addr=_client_ip(),
                status_code=401,
            )
            return jsonify({"error": "用户名或密码错误"}), 401

        if int(user_row.get("is_active", 0)) != 1:
            db.write_audit_log(
                "auth.login",
                user_id=user_row.get("id"),
                username=user_row.get("username", username),
                role=user_row.get("role", ""),
                resource_type="user",
                resource_id=str(user_row.get("id", "")),
                detail_json={"success": False, "reason": "user_disabled"},
                ip_addr=_client_ip(),
                status_code=403,
            )
            return jsonify({"error": "该账号已被禁用，请联系系统管理员"}), 403

        db.update_user_last_login(int(user_row["id"]))
        safe_user = db.get_user_by_id(int(user_row["id"])) or db.sanitize_user(user_row)
        token = security.create_access_token(safe_user)
        _audit(
            "auth.login",
            user=safe_user,
            resource_type="user",
            resource_id=str(safe_user["id"]),
            detail={"success": True},
            status_code=200,
        )
        return jsonify({"token": token, "user": safe_user})

    @app.route("/api/webhooks/trigger/<token>", methods=["POST"])
    def api_webhook_trigger(token: str):
        token_hash = security.hash_webhook_token(token)
        wh = db.get_webhook_by_hash(token_hash)
        if not wh or int(wh.get("is_enabled", 0)) != 1:
            db.write_audit_log(
                "webhook.trigger",
                username="webhook",
                resource_type="webhook",
                detail_json={"success": False, "reason": "invalid_or_disabled_token"},
                ip_addr=_client_ip(),
                status_code=401,
            )
            return jsonify({"error": "Webhook Token 无效或已禁用"}), 401

        body = request.get_json(silent=True) or {}
        pid = int(wh["project_id"])
        env_id = body.get("env_id", wh.get("env_id"))
        if env_id is not None and str(env_id).strip() != "":
            try:
                env_id = int(env_id)
            except (TypeError, ValueError):
                return jsonify({"error": "指定的环境 ID 无效"}), 400
            env_obj = db.get_environment(env_id)
            if not env_obj or int(env_obj["project_id"]) != pid:
                return jsonify({"error": "指定的环境不存在或不属于该 Webhook 所属项目"}), 400
        else:
            env_id = None

        module = str(body.get("module") or wh.get("module") or "全部模块")
        try:
            concurrency = max(1, min(10, int(body.get("concurrency", wh.get("concurrency", 1)) or 1)))
        except (TypeError, ValueError):
            concurrency = 1

        db.touch_webhook_triggered(int(wh["id"]))
        actor = f"webhook:{wh['name']}"
        outcome = test_runner.execute_suite(
            app,
            project_id=pid,
            env_id=env_id,
            module=module,
            concurrency=concurrency,
            trigger_type="webhook",
            triggered_by=actor,
            async_mode=False,
        )
        if "error" in outcome:
            db.write_audit_log(
                "webhook.trigger",
                username=actor,
                role="webhook",
                project_id=pid,
                resource_type="webhook",
                resource_id=str(wh["id"]),
                detail_json={"webhook_name": wh["name"], "error": outcome["error"]},
                ip_addr=_client_ip(),
                status_code=400,
            )
            return jsonify(outcome), 400

        run_obj = outcome["run"]
        db.write_audit_log(
            "webhook.trigger",
            username=actor,
            role="webhook",
            project_id=pid,
            resource_type="test_run",
            resource_id=str(run_obj.get("id", "")),
            detail_json={
                "webhook_id": wh["id"],
                "webhook_name": wh["name"],
                "run_code": run_obj.get("run_code"),
                "pass_rate": run_obj.get("pass_rate"),
                "failed": run_obj.get("failed"),
            },
            ip_addr=_client_ip(),
            status_code=200,
        )
        return jsonify({
            "run": run_obj,
            "results": outcome["results"],
            "pass_rate": run_obj.get("pass_rate"),
            "failed": run_obj.get("failed"),
        })

    # ------------------------------------------------------------------
    # Protected Auth & User Administration Routes
    # ------------------------------------------------------------------

    @app.route("/api/auth/me", methods=["GET"])
    @security.require_auth
    def api_auth_me():
        user = security.get_current_user()
        assert user is not None
        if user.get("role") == "admin":
            projects = db.list_projects()
        else:
            projects = db.list_projects(user_id=int(user["id"]))
        return jsonify({"user": user, "projects": projects})

    @app.route("/api/auth/change-password", methods=["POST"])
    @security.require_auth
    def api_auth_change_password():
        user = security.get_current_user()
        assert user is not None
        body = request.get_json(silent=True) or {}
        old_pwd = str(body.get("old_password", "") or "")
        new_pwd = str(body.get("new_password", "") or "")

        full_user = db.get_user_by_id(int(user["id"]), include_hash=True)
        if not full_user or not security.verify_password(old_pwd, full_user.get("password_hash", "")):
            return jsonify({"error": "原密码不正确"}), 400
        if len(new_pwd) < 6:
            return jsonify({"error": "新密码长度至少需要 6 位"}), 400

        db.update_user(int(user["id"]), password_hash=security.hash_password(new_pwd))
        _audit("auth.change_password", user=user, resource_type="user", resource_id=str(user["id"]))
        return jsonify({"message": "密码修改成功"})

    @app.route("/api/users", methods=["GET", "POST"])
    @security.require_admin
    def api_users():
        actor = security.get_current_user()
        if request.method == "GET":
            return jsonify({"users": db.list_users()})

        body = request.get_json(silent=True) or {}
        username = str(body.get("username", "") or "").strip()
        password = str(body.get("password", "") or "")
        role = str(body.get("role", "member") or "member").strip().lower()
        display_name = str(body.get("display_name", "") or "").strip() or username
        is_active = 1 if body.get("is_active", 1) else 0

        if len(username) < 2:
            return jsonify({"error": "用户名长度至少需要 2 个字符"}), 400
        if len(password) < 6:
            return jsonify({"error": "密码长度至少需要 6 位"}), 400
        if role not in ("admin", "member", "viewer"):
            return jsonify({"error": "无效角色，仅支持 admin / member / viewer"}), 400
        if db.get_user_by_username(username):
            return jsonify({"error": "用户名已存在"}), 409

        created = db.create_user(
            username=username,
            password_hash=security.hash_password(password),
            role=role,
            display_name=display_name,
            is_active=is_active,
        )
        _audit(
            "user.create",
            user=actor,
            resource_type="user",
            resource_id=str(created["id"]),
            detail={"username": username, "role": role, "is_active": is_active},
            status_code=201,
        )
        return jsonify({"user": created}), 201

    @app.route("/api/users/<int:user_id>", methods=["PUT", "PATCH", "DELETE"])
    @security.require_admin
    def api_user_detail(user_id: int):
        actor = security.get_current_user()
        assert actor is not None
        target = db.get_user_by_id(user_id)
        if not target:
            return jsonify({"error": "用户不存在"}), 404

        if request.method == "DELETE":
            if int(actor["id"]) == user_id:
                return jsonify({"error": "不能删除当前登录管理员账号"}), 400
            if target.get("role") == "admin" and int(target.get("is_active", 0)) == 1:
                if db.count_active_admins() <= 1:
                    return jsonify({"error": "不能删除系统中最后一个活跃管理员"}), 400
            with db._DB_LOCK:
                with db.get_conn() as conn:
                    conn.execute("UPDATE projects SET owner_id = NULL WHERE owner_id = ?", (user_id,))
                    conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
                    conn.commit()
            _audit(
                "user.delete",
                user=actor,
                resource_type="user",
                resource_id=str(user_id),
                detail={"username": target.get("username")},
            )
            return jsonify({"deleted": user_id})

        body = request.get_json(silent=True) or {}
        updates: dict[str, Any] = {}
        new_role = str(body.get("role", target["role"]) or target["role"]).strip().lower()
        if new_role not in ("admin", "member", "viewer"):
            return jsonify({"error": "无效角色，仅支持 admin / member / viewer"}), 400
        new_active = (1 if body["is_active"] else 0) if "is_active" in body else int(target["is_active"])

        was_active_admin = target["role"] == "admin" and int(target["is_active"]) == 1
        will_be_active_admin = new_role == "admin" and new_active == 1
        if was_active_admin and not will_be_active_admin and db.count_active_admins() <= 1:
            return jsonify({"error": "不能降级或禁用系统中最后一个活跃管理员"}), 400

        if "role" in body:
            updates["role"] = new_role
        if "is_active" in body:
            updates["is_active"] = new_active
        if "display_name" in body:
            updates["display_name"] = str(body["display_name"] or "").strip() or target["username"]
        if body.get("password"):
            pwd = str(body["password"])
            if len(pwd) < 6:
                return jsonify({"error": "密码长度至少需要 6 位"}), 400
            updates["password_hash"] = security.hash_password(pwd)

        updated = db.update_user(user_id, **updates)
        _audit(
            "user.update",
            user=actor,
            resource_type="user",
            resource_id=str(user_id),
            detail={"username": target["username"], "updated_fields": sorted(k for k in updates if k != "password_hash")},
        )
        return jsonify({"user": updated})

    # ------------------------------------------------------------------
    # Projects & Members Routes
    # ------------------------------------------------------------------

    @app.route("/api/projects", methods=["GET", "POST"])
    @security.require_auth
    def api_projects():
        user = security.get_current_user()
        assert user is not None
        if request.method == "GET":
            if user.get("role") == "admin":
                projects = db.list_projects()
            else:
                projects = db.list_projects(user_id=int(user["id"]))
            return jsonify({"projects": projects})

        if user.get("role") == "viewer":
            return jsonify({"error": "只读角色无权创建项目"}), 403

        body = request.get_json(silent=True) or {}
        name = str(body.get("name", "") or "").strip()
        if not name:
            return jsonify({"error": "项目名称不能为空"}), 400
        description = str(body.get("description", "") or "").strip()
        prj = db.create_project(name=name, description=description, owner_id=int(user["id"]))
        _audit(
            "project.create",
            user=user,
            project_id=int(prj["id"]),
            resource_type="project",
            resource_id=str(prj["id"]),
            detail={"project_code": prj.get("project_code"), "name": name},
            status_code=201,
        )
        return jsonify({"project": prj}), 201

    @app.route("/api/projects/<int:project_id>", methods=["GET", "PUT", "DELETE"])
    @security.require_auth
    def api_project_detail(project_id: int):
        user = security.get_current_user()
        if request.method == "GET":
            pid, eff_role, err = security.resolve_project_access(project_id, write=False)
            if err:
                return err
            prj = db.get_project(pid)  # type: ignore[arg-type]
            return jsonify({"project": prj, "effective_role": eff_role})

        pid, _, err = security.resolve_project_access(project_id, project_admin=True)
        if err:
            return err

        if request.method == "DELETE":
            if pid == 1:
                return jsonify({"error": "内置默认项目不可删除"}), 400
            db.delete_project(pid)  # type: ignore[arg-type]
            _audit("project.delete", user=user, project_id=pid, resource_type="project", resource_id=str(pid))
            return jsonify({"deleted": pid})

        body = request.get_json(silent=True) or {}
        updates: dict[str, Any] = {}
        if "name" in body and str(body["name"]).strip():
            updates["name"] = str(body["name"]).strip()
        if "description" in body:
            updates["description"] = str(body["description"] or "").strip()
        if "default_env_id" in body and body["default_env_id"] is not None:
            try:
                def_env_id = int(body["default_env_id"])
            except (TypeError, ValueError):
                return jsonify({"error": "无效的默认环境 ID"}), 400
            env = db.get_environment(def_env_id)
            if not env or int(env["project_id"]) != pid:
                return jsonify({"error": "默认环境不属于当前项目"}), 400
            updates["default_env_id"] = def_env_id

        updated = db.update_project(pid, **updates)  # type: ignore[arg-type]
        _audit(
            "project.update",
            user=user,
            project_id=pid,
            resource_type="project",
            resource_id=str(pid),
            detail=updates,
        )
        return jsonify({"project": updated})

    @app.route("/api/projects/<int:project_id>/members", methods=["GET", "POST"])
    @security.require_auth
    def api_project_members(project_id: int):
        user = security.get_current_user()
        if request.method == "GET":
            pid, _, err = security.resolve_project_access(project_id, write=False)
            if err:
                return err
            return jsonify({"members": db.list_project_members(pid)})  # type: ignore[arg-type]

        pid, _, err = security.resolve_project_access(project_id, project_admin=True)
        if err:
            return err

        body = request.get_json(silent=True) or {}
        raw_uid = body.get("user_id")
        try:
            target_uid = int(raw_uid)
        except (TypeError, ValueError):
            return jsonify({"error": "无效的用户 ID"}), 400

        target_user = db.get_user_by_id(target_uid)
        if not target_user:
            return jsonify({"error": "目标用户不存在"}), 404

        role = str(body.get("role", "member") or "member").strip().lower()
        if role not in ("admin", "member", "viewer"):
            return jsonify({"error": "无效项目角色，仅支持 admin / member / viewer"}), 400

        member = db.upsert_project_member(pid, target_uid, role=role)  # type: ignore[arg-type]
        _audit(
            "project.member_upsert",
            user=user,
            project_id=pid,
            resource_type="project_member",
            resource_id=str(target_uid),
            detail={"target_username": target_user["username"], "role": role},
            status_code=201,
        )
        return jsonify({"member": member}), 201

    @app.route("/api/projects/<int:project_id>/members/<int:target_user_id>", methods=["DELETE"])
    @security.require_auth
    def api_project_member_delete(project_id: int, target_user_id: int):
        user = security.get_current_user()
        pid, _, err = security.resolve_project_access(project_id, project_admin=True)
        if err:
            return err

        prj = db.get_project(pid)  # type: ignore[arg-type]
        if prj and prj.get("owner_id") == target_user_id:
            return jsonify({"error": "不能移除项目创建者"}), 400

        removed = db.remove_project_member(pid, target_user_id)  # type: ignore[arg-type]
        if not removed:
            return jsonify({"error": "该用户不是当前项目成员"}), 404
        _audit(
            "project.member_remove",
            user=user,
            project_id=pid,
            resource_type="project_member",
            resource_id=str(target_user_id),
        )
        return jsonify({"deleted": target_user_id})

    # ------------------------------------------------------------------
    # Environments Routes
    # ------------------------------------------------------------------

    @app.route("/api/environments", methods=["GET", "POST"])
    @security.require_auth
    def api_environments():
        user = security.get_current_user()
        if request.method == "GET":
            pid, _, err = security.resolve_project_access(
                request.args.get("project_id"),
                write=False,
                allow_empty_project=True,
            )
            if err:
                return err
            if pid is None:
                return jsonify({"environments": []})
            return jsonify({"environments": db.list_environments(pid)})

        body = request.get_json(silent=True) or {}
        pid, _, err = security.resolve_project_access(body.get("project_id"), write=True)
        if err:
            return err
        env = db.create_environment(pid, body)  # type: ignore[arg-type]
        _audit(
            "environment.create",
            user=user,
            project_id=pid,
            resource_type="environment",
            resource_id=str(env["id"]),
            detail={"name": env.get("name"), "auth_type": env.get("auth_type")},
            status_code=201,
        )
        return jsonify({"environment": env}), 201

    @app.route("/api/environments/<int:env_id>", methods=["PUT", "DELETE"])
    @security.require_auth
    def api_environment_detail(env_id: int):
        user = security.get_current_user()
        existing = db.get_environment(env_id)
        if not existing:
            return jsonify({"error": "环境不存在"}), 404

        pid, _, err = security.resolve_project_access(existing["project_id"], write=True)
        if err:
            return err

        if request.method == "DELETE":
            db.delete_environment(env_id)
            _audit(
                "environment.delete",
                user=user,
                project_id=pid,
                resource_type="environment",
                resource_id=str(env_id),
                detail={"name": existing.get("name")},
            )
            return jsonify({"deleted": env_id})

        body = request.get_json(silent=True) or {}
        updated = db.update_environment(env_id, body)
        _audit(
            "environment.update",
            user=user,
            project_id=pid,
            resource_type="environment",
            resource_id=str(env_id),
            detail={"name": updated.get("name") if updated else existing.get("name")},
        )
        return jsonify({"environment": updated})

    # ------------------------------------------------------------------
    # Presets & Dashboard
    # ------------------------------------------------------------------

    @app.route("/api/presets")
    @security.require_auth
    def presets():
        return jsonify({"presets": db.PRESET_REQUIREMENTS})

    @app.route("/api/dashboard")
    @security.require_auth
    def dashboard():
        pid, _, err = security.resolve_project_access(
            request.args.get("project_id"),
            write=False,
            allow_empty_project=True,
        )
        if err:
            return err

        if pid is None:
            return jsonify({
                "project_id": None,
                "kpis": {
                    "total_cases": 0,
                    "latest_pass_rate": 0.0,
                    "total_defects": 0,
                    "open_defects": 0,
                    "method_coverage": "0%",
                    "covered_methods": 0,
                },
                "trend": [],
                "severity_dist": {"P0": 0, "P1": 0, "P2": 0},
                "category_dist": {},
                "recent_runs": [],
                "settings": db.get_all_settings(),
            })

        with db.get_conn() as conn:
            total_cases = conn.execute(
                "SELECT COUNT(*) FROM test_cases WHERE project_id = ?", (pid,)
            ).fetchone()[0]
            runs = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM test_runs WHERE project_id = ? ORDER BY id DESC LIMIT 8",
                    (pid,),
                ).fetchall()
            ]
            defects = [
                dict(d)
                for d in conn.execute(
                    "SELECT * FROM defects WHERE project_id = ? ORDER BY id DESC",
                    (pid,),
                ).fetchall()
            ]
            cat_rows = conn.execute(
                "SELECT category, COUNT(*) AS cnt FROM test_cases WHERE project_id = ? GROUP BY category",
                (pid,),
            ).fetchall()

        latest_rate = runs[0]["pass_rate"] if runs else 0.0
        open_defects = sum(1 for d in defects if d["status"] == "open")
        sev_dist = {"P0": 0, "P1": 0, "P2": 0}
        for d in defects:
            sev = d.get("severity", "P1")
            sev_dist[sev] = sev_dist.get(sev, 0) + 1

        cat_dist = {r["category"]: r["cnt"] for r in cat_rows}
        covered_methods = len(cat_dist)
        method_coverage = f"{min(100, int(round(covered_methods / 4 * 100)))}%"
        trend = list(reversed([
            {
                "run_code": r["run_code"],
                "sut_version": r["sut_version"],
                "pass_rate": r["pass_rate"],
                "passed": r["passed"],
                "failed": r["failed"],
                "total": r["total"],
            }
            for r in runs[:6]
        ]))

        return jsonify({
            "project_id": pid,
            "kpis": {
                "total_cases": total_cases,
                "latest_pass_rate": latest_rate,
                "total_defects": len(defects),
                "open_defects": open_defects,
                "method_coverage": method_coverage,
                "covered_methods": covered_methods,
            },
            "trend": trend,
            "severity_dist": sev_dist,
            "category_dist": cat_dist,
            "recent_runs": runs[:5],
            "settings": db.get_all_settings(),
        })

    # ------------------------------------------------------------------
    # Test Cases & Spec Importer
    # ------------------------------------------------------------------

    @app.route("/api/cases", methods=["GET", "POST"])
    @security.require_auth
    def api_cases():
        user = security.get_current_user()
        if request.method == "GET":
            pid, _, err = security.resolve_project_access(
                request.args.get("project_id"),
                write=False,
                allow_empty_project=True,
            )
            if err:
                return err
            if pid is None:
                return jsonify({"cases": []})
            module = request.args.get("module")
            category = request.args.get("category")
            return jsonify({"cases": db.list_cases(module=module, category=category, project_id=pid)})

        body = request.get_json(silent=True) or {}
        pid, _, err = security.resolve_project_access(body.get("project_id"), write=True)
        if err:
            return err
        try:
            clean_case = _validate_case_int_fields(body)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        clean_case["project_id"] = pid
        saved = db.save_cases_batch([clean_case], project_id=pid)
        _audit(
            "case.create",
            user=user,
            project_id=pid,
            resource_type="test_case",
            resource_id=str(saved[0]["id"]),
            detail={"case_code": saved[0].get("case_code"), "title": saved[0].get("title")},
            status_code=201,
        )
        return jsonify({"case": saved[0]}), 201

    @app.route("/api/cases/batch-save", methods=["POST"])
    @security.require_auth
    def api_cases_batch_save():
        user = security.get_current_user()
        body = request.get_json(silent=True) or {}
        pid, _, err = security.resolve_project_access(body.get("project_id"), write=True)
        if err:
            return err
        cases = body.get("cases") or []
        replace_module = body.get("replace_module")
        if not isinstance(cases, list) or not cases:
            return jsonify({"error": "用例列表不能为空"}), 400

        cleaned_cases: list[dict[str, Any]] = []
        try:
            for item in cases:
                if not isinstance(item, dict):
                    return jsonify({"error": "用例列表包含无效对象"}), 400
                item_pid = _parse_int(item.get("project_id"), "project_id", default=None, min_val=1)
                if item_pid is not None and item_pid != pid:
                    return jsonify({"error": "禁止跨项目批量写入用例"}), 403
                clean_item = _validate_case_int_fields(item)
                clean_item["project_id"] = pid
                cleaned_cases.append(clean_item)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        saved = db.save_cases_batch(cleaned_cases, replace_module=replace_module, project_id=pid)
        _audit(
            "case.batch_save",
            user=user,
            project_id=pid,
            resource_type="test_case",
            detail={"saved_count": len(saved), "replace_module": replace_module},
            status_code=201,
        )
        return jsonify({"saved_count": len(saved), "cases": saved}), 201

    @app.route("/api/cases/<int:case_id>", methods=["PUT", "DELETE"])
    @security.require_auth
    def api_case_detail(case_id: int):
        user = security.get_current_user()
        existing = db.get_case(case_id)
        if not existing:
            return jsonify({"error": "用例不存在"}), 404

        pid, _, err = security.resolve_project_access(existing["project_id"], write=True)
        if err:
            return err

        if request.method == "DELETE":
            db.delete_case(case_id)
            _audit(
                "case.delete",
                user=user,
                project_id=pid,
                resource_type="test_case",
                resource_id=str(case_id),
                detail={"case_code": existing.get("case_code")},
            )
            return jsonify({"deleted": case_id})

        body = request.get_json(silent=True) or {}
        try:
            clean_body = _validate_case_int_fields(body)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        updated = db.update_case(case_id, clean_body)
        _audit(
            "case.update",
            user=user,
            project_id=pid,
            resource_type="test_case",
            resource_id=str(case_id),
            detail={"case_code": existing.get("case_code")},
        )
        return jsonify({"case": updated})

    @app.route("/api/import/spec", methods=["POST"])
    @security.require_auth
    def api_import_spec():
        user = security.get_current_user()
        if request.content_type and "multipart/form-data" in request.content_type.lower():
            raw_pid = request.form.get("project_id")
            fmt = str(request.form.get("format", "auto") or "auto")
            auto_save = _parse_bool(request.form.get("auto_save"), default=True)
            gen_neg = _parse_bool(request.form.get("generate_negative_cases"), default=False)
            uploaded = request.files.get("file")
            if uploaded:
                content = uploaded.read().decode("utf-8", errors="replace")
            else:
                content = str(request.form.get("content", "") or "")
        else:
            body = request.get_json(silent=True) or {}
            raw_pid = body.get("project_id")
            fmt = str(body.get("format", "auto") or "auto")
            auto_save = _parse_bool(body.get("auto_save"), default=True)
            gen_neg = _parse_bool(body.get("generate_negative_cases"), default=False)
            content = str(body.get("content", "") or "")

        pid, _, err = security.resolve_project_access(raw_pid, write=True)
        if err:
            return err

        try:
            parsed = spec_importer.parse_spec_content(
                content,
                fmt=fmt,
                generate_negative_cases=gen_neg,
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        cases = parsed["cases"]
        saved_count = 0
        if auto_save and cases:
            cases = db.save_cases_batch(cases, project_id=pid)
            saved_count = len(cases)

        _audit(
            "spec.import",
            user=user,
            project_id=pid,
            resource_type="test_case",
            detail={
                "spec_type": parsed.get("spec_type"),
                "title": parsed.get("title"),
                "parsed_count": len(cases),
                "saved_count": saved_count,
                "auto_save": auto_save,
            },
        )
        return jsonify({
            "spec_type": parsed.get("spec_type"),
            "title": parsed.get("title"),
            "base_url": parsed.get("base_url"),
            "saved_count": saved_count,
            "cases": cases,
        })

    # ------------------------------------------------------------------
    # Test Runner & Runs
    # ------------------------------------------------------------------

    @app.route("/api/runner/execute", methods=["POST"])
    @security.require_auth
    def api_runner_execute():
        user = security.get_current_user()
        assert user is not None
        body = request.get_json(silent=True) or {}
        pid, _, err = security.resolve_project_access(body.get("project_id"), write=True)
        if err:
            return err

        try:
            env_id = _parse_int(body.get("env_id"), "env_id", default=None, min_val=1)
            concurrency = _parse_int(body.get("concurrency"), "concurrency", default=1, min_val=1, max_val=10)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        if env_id is not None:
            env_obj = db.get_environment(env_id)
            if not env_obj:
                return jsonify({"error": "环境不存在"}), 404
            if int(env_obj["project_id"]) != pid:
                return jsonify({"error": "无权使用其他项目的环境"}), 403

        module = body.get("module") or "全部模块"
        case_ids = body.get("case_ids")
        if case_ids is not None:
            if not isinstance(case_ids, list):
                return jsonify({"error": "case_ids 必须为数组"}), 400
            try:
                case_ids = [_parse_int(c, "case_ids", min_val=1) for c in case_ids]
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400

        async_mode = bool(body.get("async", False))

        outcome = test_runner.execute_suite(
            app,
            project_id=pid,  # type: ignore[arg-type]
            env_id=env_id,
            module=module,
            case_ids=case_ids,
            concurrency=concurrency,
            trigger_type="manual",
            triggered_by=user["username"],
            async_mode=async_mode,
        )
        if "error" in outcome:
            return jsonify(outcome), 400

        status_code = 202 if async_mode else 200
        run_obj = outcome.get("run") or {}
        _audit(
            "runner.execute",
            user=user,
            project_id=pid,
            resource_type="test_run",
            resource_id=str(run_obj.get("id", "")),
            detail={
                "run_code": run_obj.get("run_code"),
                "module": module,
                "env_id": env_id,
                "concurrency": concurrency,
                "async": async_mode,
            },
            status_code=status_code,
        )
        return jsonify(outcome), status_code

    @app.route("/api/runs", methods=["GET"])
    @security.require_auth
    def api_runs():
        pid, _, err = security.resolve_project_access(
            request.args.get("project_id"),
            write=False,
            allow_empty_project=True,
        )
        if err:
            return err
        if pid is None:
            return jsonify({"runs": []})
        limit = request.args.get("limit", 20)
        try:
            lim = max(1, min(100, int(limit)))
        except (TypeError, ValueError):
            lim = 20
        return jsonify({"runs": db.list_runs(project_id=pid, limit=lim)})

    @app.route("/api/runs/<int:run_id>", methods=["GET"])
    @security.require_auth
    def api_run_detail(run_id: int):
        run = db.get_run(run_id)
        if not run:
            return jsonify({"error": "执行记录不存在"}), 404
        _, _, err = security.resolve_project_access(run["project_id"], write=False)
        if err:
            return err
        results = db.list_run_results(run_id)
        return jsonify({"run": run, "results": results})

    @app.route("/api/runs/<int:run_id>/status", methods=["GET"])
    @security.require_auth
    def api_run_status(run_id: int):
        run = db.get_run(run_id)
        if not run:
            return jsonify({"error": "执行记录不存在"}), 404
        _, _, err = security.resolve_project_access(run["project_id"], write=False)
        if err:
            return err
        return jsonify({
            "run_id": run["id"],
            "run_code": run["run_code"],
            "status": run.get("status", "completed"),
            "progress_done": run.get("progress_done", 0),
            "progress_total": run.get("progress_total", 0),
            "error_message": run.get("error_message", ""),
            "run": run,
        })

    # ------------------------------------------------------------------
    # AI Generation, Diagnosis & Defects
    # ------------------------------------------------------------------

    @app.route("/api/ai/generate", methods=["POST"])
    @security.require_auth
    def api_ai_generate():
        user = security.get_current_user()
        body = request.get_json(silent=True) or {}
        req_text = str(body.get("requirement", "") or "").strip()
        module = str(body.get("module", "") or "").strip()
        techniques = body.get("techniques") or ai_engine.ALL_TECHNIQUES
        auto_save = bool(body.get("auto_save", False))
        endpoint_spec = body.get("endpoint_spec")
        model_id = body.get("model_id")

        pid, _, err = security.resolve_project_access(
            body.get("project_id"),
            write=auto_save,
            allow_empty_project=not auto_save,
        )
        if err:
            return err

        if not req_text:
            return jsonify({"error": "请输入业务需求描述"}), 400

        mid: int | None = None
        if model_id is not None and str(model_id).strip() != "":
            try:
                mid = int(model_id)
            except (TypeError, ValueError):
                return jsonify({"error": "无效的模型 ID"}), 400
            m = db.get_llm_model(mid)
            if m and m.get("project_id") is not None and pid is not None and int(m["project_id"]) != pid:
                return jsonify({"error": "无权使用其他项目的模型"}), 403

        result = ai_engine.generate_test_cases(
            req_text,
            module=module,
            techniques=techniques,
            project_id=pid,
            model_id=mid,
            endpoint_spec=endpoint_spec if isinstance(endpoint_spec, dict) else None,
        )
        if auto_save and result["cases"]:
            cases_to_save = [{**c, "project_id": pid} for c in result["cases"]]
            result["cases"] = db.save_cases_batch(cases_to_save, project_id=pid)
            _audit(
                "ai.generate",
                user=user,
                project_id=pid,
                resource_type="test_case",
                detail={"engine_used": result.get("engine_used"), "saved_count": len(result["cases"])},
            )
        return jsonify(result)

    @app.route("/api/ai/diagnose", methods=["POST"])
    @security.require_auth
    def api_ai_diagnose():
        user = security.get_current_user()
        body = request.get_json(silent=True) or {}
        result_id = body.get("result_id")
        run_id = body.get("run_id")
        error_context = str(body.get("error_context", "") or "").strip()
        model_id = body.get("model_id")

        mid: int | None = None
        if model_id is not None and str(model_id).strip() != "":
            try:
                mid = int(model_id)
            except (TypeError, ValueError):
                return jsonify({"error": "无效的模型 ID"}), 400

        targets: list[dict[str, Any]] = []
        pid: int | None = None

        if result_id is not None and str(result_id).strip() != "":
            try:
                rid_int = int(result_id)
            except (TypeError, ValueError):
                return jsonify({"error": "无效的 result_id"}), 400
            row = db.get_run_result(rid_int)
            if not row:
                return jsonify({"error": "未找到对应的执行结果记录"}), 404
            pid, _, err = security.resolve_project_access(row["project_id"], write=True)
            if err:
                return err
            targets = [row]
        elif run_id is not None and str(run_id).strip() != "":
            try:
                run_id_int = int(run_id)
            except (TypeError, ValueError):
                return jsonify({"error": "无效的 run_id"}), 400
            run_obj = db.get_run(run_id_int)
            if not run_obj:
                return jsonify({"error": "执行记录不存在"}), 404
            pid, _, err = security.resolve_project_access(run_obj["project_id"], write=True)
            if err:
                return err
            with db.get_conn() as conn:
                rows = conn.execute(
                    "SELECT * FROM run_results WHERE run_id = ? AND project_id = ? AND passed = 0 ORDER BY id ASC",
                    (run_id_int, pid),
                ).fetchall()
                targets = [dict(r) for r in rows]
        else:
            pid, _, err = security.resolve_project_access(body.get("project_id"), write=True)
            if err:
                return err
            with db.get_conn() as conn:
                latest_run = conn.execute(
                    "SELECT id FROM test_runs WHERE project_id = ? AND failed > 0 ORDER BY id DESC LIMIT 1",
                    (pid,),
                ).fetchone()
                if latest_run:
                    rows = conn.execute(
                        "SELECT * FROM run_results WHERE run_id = ? AND project_id = ? AND passed = 0 ORDER BY id ASC",
                        (latest_run["id"], pid),
                    ).fetchall()
                    targets = [dict(r) for r in rows]

        if not targets:
            return jsonify({"error": "未找到需要诊断的失败用例，请先在 v1.0 靶场下执行测试。"}), 400

        if mid is not None:
            m = db.get_llm_model(mid)
            if m and m.get("project_id") is not None and int(m["project_id"]) != pid:
                return jsonify({"error": "无权使用其他项目的模型"}), 403

        created_defects: list[dict[str, Any]] = []
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with db._DB_LOCK:
            with db.get_conn() as conn:
                if not result_id and targets:
                    target_run_id = targets[0]["run_id"]
                    conn.execute(
                        "DELETE FROM defects WHERE project_id = ? AND run_id != ?",
                        (pid, target_run_id),
                    )
                for item in targets:
                    existing = conn.execute(
                        "SELECT * FROM defects WHERE result_id = ?", (item["id"],)
                    ).fetchone()
                    if existing:
                        created_defects.append(dict(existing))
                        continue

                    diag = ai_engine.diagnose_failure(
                        item,
                        project_id=pid,
                        model_id=mid,
                        error_context=error_context,
                    )
                    bug_code = db.next_code("defects", "BUG", conn=conn)
                    err_ctx = security.redact_text(
                        error_context or str(item.get("error_log") or item.get("failure_reason") or "")
                    )[:500]
                    cur = conn.execute(
                        """
                        INSERT INTO defects (
                            project_id, bug_code, run_id, result_id, case_code, title, severity,
                            bug_type, repro_steps, root_cause, fix_suggestion,
                            fix_code_diff, status, engine_mode, error_context, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)
                        """,
                        (
                            pid,
                            bug_code,
                            item["run_id"],
                            item["id"],
                            item["case_code"],
                            diag["title"],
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
                    created_defects.append(dict(row))
                conn.commit()

        _audit(
            "ai.diagnose",
            user=user,
            project_id=pid,
            resource_type="defect",
            detail={"diagnosed_count": len(created_defects), "run_id": targets[0]["run_id"]},
        )
        return jsonify({"diagnosed_count": len(created_defects), "defects": created_defects})

    @app.route("/api/defects", methods=["GET", "POST"])
    @security.require_auth
    def api_defects():
        user = security.get_current_user()
        if request.method == "GET":
            pid, _, err = security.resolve_project_access(
                request.args.get("project_id"),
                write=False,
                allow_empty_project=True,
            )
            if err:
                return err
            if pid is None:
                return jsonify({"defects": []})
            status = request.args.get("status")
            return jsonify({"defects": db.list_defects(project_id=pid, status=status)})

        body = request.get_json(silent=True) or {}
        pid, _, err = security.resolve_project_access(body.get("project_id"), write=True)
        if err:
            return err
        title = str(body.get("title", "") or "").strip()
        if not title:
            return jsonify({"error": "缺陷标题不能为空"}), 400
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with db._DB_LOCK:
            with db.get_conn() as conn:
                bug_code = db.next_code("defects", "BUG", conn=conn)
                cur = conn.execute(
                    """
                    INSERT INTO defects (
                        project_id, bug_code, run_id, result_id, case_code, title, severity,
                        bug_type, repro_steps, root_cause, fix_suggestion, fix_code_diff,
                        status, engine_mode, error_context, assigned_to, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual', ?, ?, ?, ?)
                    """,
                    (
                        pid,
                        bug_code,
                        body.get("run_id"),
                        body.get("result_id"),
                        str(body.get("case_code", "") or ""),
                        title,
                        str(body.get("severity", "P1") or "P1"),
                        str(body.get("bug_type", "功能缺陷") or "功能缺陷"),
                        str(body.get("repro_steps", "") or ""),
                        str(body.get("root_cause", "") or ""),
                        str(body.get("fix_suggestion", "") or ""),
                        str(body.get("fix_code_diff", "") or ""),
                        "open",
                        security.redact_text(str(body.get("error_context", "") or ""))[:500],
                        body.get("assigned_to"),
                        now,
                        now,
                    ),
                )
                row = conn.execute("SELECT * FROM defects WHERE id = ?", (cur.lastrowid,)).fetchone()
                conn.commit()
        defect = dict(row)
        _audit(
            "defect.create",
            user=user,
            project_id=pid,
            resource_type="defect",
            resource_id=str(defect["id"]),
            detail={"bug_code": bug_code, "title": title},
            status_code=201,
        )
        return jsonify({"defect": defect}), 201

    @app.route("/api/defects/<int:defect_id>", methods=["PUT", "PATCH"])
    @security.require_auth
    def api_defect_update(defect_id: int):
        user = security.get_current_user()
        existing = db.get_defect(defect_id)
        if not existing:
            return jsonify({"error": "缺陷不存在"}), 404
        pid, _, err = security.resolve_project_access(existing["project_id"], write=True)
        if err:
            return err

        body = request.get_json(silent=True) or {}
        updates: dict[str, Any] = {}
        if "status" in body:
            status = body["status"]
            if status not in ("open", "verified"):
                return jsonify({"error": "非法状态"}), 400
            updates["status"] = status
        if "severity" in body:
            if body["severity"] not in ("P0", "P1", "P2"):
                return jsonify({"error": "非法严重程度"}), 400
            updates["severity"] = body["severity"]
        if "assigned_to" in body:
            updates["assigned_to"] = body["assigned_to"]

        updated = db.update_defect(defect_id, **updates)
        _audit(
            "defect.update",
            user=user,
            project_id=pid,
            resource_type="defect",
            resource_id=str(defect_id),
            detail=updates,
        )
        return jsonify({"defect": updated})

    # ------------------------------------------------------------------
    # Schedules & Webhooks Management
    # ------------------------------------------------------------------

    @app.route("/api/schedules", methods=["GET", "POST"])
    @security.require_auth
    def api_schedules():
        user = security.get_current_user()
        assert user is not None
        if request.method == "GET":
            pid, _, err = security.resolve_project_access(
                request.args.get("project_id"),
                write=False,
                allow_empty_project=True,
            )
            if err:
                return err
            if pid is None:
                return jsonify({"schedules": []})
            return jsonify({"schedules": db.list_schedules(project_id=pid)})

        body = request.get_json(silent=True) or {}
        pid, _, err = security.resolve_project_access(body.get("project_id"), write=True)
        if err:
            return err

        try:
            sched_env_id = _parse_int(body.get("env_id"), "env_id", default=None, min_val=1)
            interval_sec = _parse_int(body.get("interval_seconds"), "interval_seconds", default=3600, min_val=1)
            concurrency = _parse_int(body.get("concurrency"), "concurrency", default=1, min_val=1, max_val=10)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        if sched_env_id is not None:
            env = db.get_environment(sched_env_id)
            if not env or int(env["project_id"]) != pid:
                return jsonify({"error": "环境不存在或不属于当前项目"}), 400

        stype = str(body.get("schedule_type", "interval") or "interval").strip().lower()
        cron_expr = str(body.get("cron_expr", "") or "").strip()
        try:
            next_run_at = scheduler_service.compute_next_run_at(
                stype, interval_sec, cron_expr
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        payload = dict(body)
        payload["env_id"] = sched_env_id
        payload["interval_seconds"] = interval_sec
        payload["concurrency"] = concurrency
        payload["schedule_type"] = stype
        payload["next_run_at"] = next_run_at
        sched = db.create_schedule(pid, payload, created_by=int(user["id"]))  # type: ignore[arg-type]
        _audit(
            "schedule.create",
            user=user,
            project_id=pid,
            resource_type="schedule",
            resource_id=str(sched["id"]),
            detail={"name": sched.get("name"), "schedule_type": stype},
            status_code=201,
        )
        return jsonify({"schedule": sched}), 201

    @app.route("/api/schedules/<int:schedule_id>", methods=["PUT", "DELETE"])
    @security.require_auth
    def api_schedule_detail(schedule_id: int):
        user = security.get_current_user()
        existing = db.get_schedule(schedule_id)
        if not existing:
            return jsonify({"error": "定时任务不存在"}), 404
        pid, _, err = security.resolve_project_access(existing["project_id"], write=True)
        if err:
            return err

        if request.method == "DELETE":
            db.delete_schedule(schedule_id)
            _audit(
                "schedule.delete",
                user=user,
                project_id=pid,
                resource_type="schedule",
                resource_id=str(schedule_id),
                detail={"name": existing.get("name")},
            )
            return jsonify({"deleted": schedule_id})

        body = request.get_json(silent=True) or {}
        try:
            if "env_id" in body:
                sched_env_id = _parse_int(body.get("env_id"), "env_id", default=None, min_val=1)
            else:
                sched_env_id = existing["env_id"]
            interval_sec = _parse_int(
                body.get("interval_seconds"),
                "interval_seconds",
                default=int(existing["interval_seconds"] or 3600),
                min_val=1,
            )
            concurrency = _parse_int(
                body.get("concurrency"),
                "concurrency",
                default=int(existing["concurrency"] or 1),
                min_val=1,
                max_val=10,
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        if sched_env_id is not None:
            env = db.get_environment(sched_env_id)
            if not env or int(env["project_id"]) != pid:
                return jsonify({"error": "环境不存在或不属于当前项目"}), 400

        stype = str(body.get("schedule_type", existing["schedule_type"]) or "interval").strip().lower()
        cron_expr = str(body.get("cron_expr", existing["cron_expr"]) or "").strip()
        try:
            next_run_at = scheduler_service.compute_next_run_at(
                stype, interval_sec, cron_expr
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        payload = dict(body)
        payload["env_id"] = sched_env_id
        payload["interval_seconds"] = interval_sec
        payload["concurrency"] = concurrency
        payload["schedule_type"] = stype
        payload["next_run_at"] = body.get("next_run_at") or next_run_at
        updated = db.update_schedule(schedule_id, payload)
        _audit(
            "schedule.update",
            user=user,
            project_id=pid,
            resource_type="schedule",
            resource_id=str(schedule_id),
            detail={"name": updated.get("name") if updated else existing.get("name")},
        )
        return jsonify({"schedule": updated})

    @app.route("/api/schedules/<int:schedule_id>/trigger", methods=["POST"])
    @security.require_auth
    def api_schedule_trigger(schedule_id: int):
        user = security.get_current_user()
        assert user is not None
        existing = db.get_schedule(schedule_id)
        if not existing:
            return jsonify({"error": "定时任务不存在"}), 404
        pid, _, err = security.resolve_project_access(existing["project_id"], write=True)
        if err:
            return err

        outcome = scheduler_service.trigger_schedule_now(
            app, schedule_id, triggered_by=user["username"]
        )
        if "error" in outcome:
            return jsonify(outcome), 400
        _audit(
            "schedule.trigger",
            user=user,
            project_id=pid,
            resource_type="schedule",
            resource_id=str(schedule_id),
        )
        return jsonify(outcome)

    @app.route("/api/webhooks", methods=["GET", "POST"])
    @security.require_auth
    def api_webhooks():
        user = security.get_current_user()
        assert user is not None
        if request.method == "GET":
            pid, _, err = security.resolve_project_access(
                request.args.get("project_id"),
                write=False,
                allow_empty_project=True,
            )
            if err:
                return err
            if pid is None:
                return jsonify({"webhooks": []})
            return jsonify({"webhooks": db.list_webhook_tokens(pid)})

        body = request.get_json(silent=True) or {}
        pid, _, err = security.resolve_project_access(body.get("project_id"), write=True)
        if err:
            return err

        try:
            env_id = _parse_int(body.get("env_id"), "env_id", default=None, min_val=1)
            concurrency = _parse_int(body.get("concurrency"), "concurrency", default=1, min_val=1, max_val=10)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        if env_id is not None:
            env = db.get_environment(env_id)
            if not env or int(env["project_id"]) != pid:
                return jsonify({"error": "环境不存在或不属于当前项目"}), 400

        name = str(body.get("name", "CI/CD Webhook") or "CI/CD Webhook").strip()
        module = str(body.get("module", "全部模块") or "全部模块")
        raw_token, token_hash, token_prefix = security.generate_webhook_token()

        wh = db.create_webhook_token(
            project_id=pid,  # type: ignore[arg-type]
            name=name,
            token_hash=token_hash,
            token_prefix=token_prefix,
            env_id=env_id,
            module=module,
            concurrency=concurrency,
            created_by=int(user["id"]),
        )
        _audit(
            "webhook.create",
            user=user,
            project_id=pid,
            resource_type="webhook",
            resource_id=str(wh["id"]),
            detail={"name": name, "token_prefix": token_prefix},
            status_code=201,
        )
        return jsonify({"webhook": wh, "token": raw_token}), 201

    @app.route("/api/webhooks/<int:webhook_id>", methods=["DELETE"])
    @security.require_auth
    def api_webhook_delete(webhook_id: int):
        user = security.get_current_user()
        existing = db.get_webhook_token(webhook_id)
        if not existing:
            return jsonify({"error": "Webhook 不存在"}), 404
        pid, _, err = security.resolve_project_access(existing["project_id"], write=True)
        if err:
            return err

        db.delete_webhook_token(webhook_id)
        _audit(
            "webhook.delete",
            user=user,
            project_id=pid,
            resource_type="webhook",
            resource_id=str(webhook_id),
            detail={"name": existing.get("name"), "token_prefix": existing.get("token_prefix")},
        )
        return jsonify({"deleted": webhook_id})

    # ------------------------------------------------------------------
    # Multi-Model Management & System Settings
    # ------------------------------------------------------------------

    @app.route("/api/models", methods=["GET", "POST"])
    @security.require_auth
    def api_models():
        user = security.get_current_user()
        assert user is not None
        if request.method == "GET":
            raw_pid = request.args.get("project_id")
            if raw_pid is not None and str(raw_pid).strip() != "":
                pid, _, err = security.resolve_project_access(raw_pid, write=False)
                if err:
                    return err
                models = db.list_llm_models(project_id=pid, include_global=True)
            elif user.get("role") == "admin":
                models = db.list_llm_models()
            else:
                allowed = security.get_accessible_project_ids(user)
                models = db.list_llm_models(allowed_project_ids=allowed)
            return jsonify({"models": models})

        body = request.get_json(silent=True) or {}
        raw_pid = body.get("project_id")
        pid: int | None = None
        if raw_pid in (None, "", "null"):
            if user.get("role") != "admin":
                return jsonify({"error": "仅系统管理员可创建全局模型"}), 403
        else:
            pid, _, err = security.resolve_project_access(raw_pid, write=True)
            if err:
                return err

        if not str(body.get("base_url", "")).strip() or not str(body.get("model_name", "")).strip():
            return jsonify({"error": "请填写完整的 Base URL 和模型名称"}), 400

        payload = dict(body)
        payload["project_id"] = pid
        created = db.create_llm_model(payload, created_by=int(user["id"]))
        _audit(
            "model.create",
            user=user,
            project_id=pid,
            resource_type="llm_model",
            resource_id=str(created["id"]),
            detail={"name": created.get("name"), "model_name": created.get("model_name")},
            status_code=201,
        )
        return jsonify({"model": created}), 201

    @app.route("/api/models/<int:model_id>", methods=["PUT", "DELETE"])
    @security.require_auth
    def api_model_detail(model_id: int):
        user = security.get_current_user()
        assert user is not None
        existing = db.get_llm_model(model_id)
        if not existing:
            return jsonify({"error": "模型不存在"}), 404

        m_pid = existing.get("project_id")
        if m_pid is None:
            if user.get("role") != "admin":
                return jsonify({"error": "仅系统管理员可修改或删除全局模型"}), 403
        else:
            _, _, err = security.resolve_project_access(m_pid, write=True)
            if err:
                return err

        if request.method == "DELETE":
            db.delete_llm_model(model_id)
            _audit(
                "model.delete",
                user=user,
                project_id=m_pid,
                resource_type="llm_model",
                resource_id=str(model_id),
                detail={"name": existing.get("name")},
            )
            return jsonify({"deleted": model_id})

        body = request.get_json(silent=True) or {}
        if "project_id" in body:
            target_pid = body["project_id"]
            if target_pid in (None, "", "null"):
                if user.get("role") != "admin":
                    return jsonify({"error": "仅系统管理员可将模型设为全局"}), 403
            else:
                _, _, err = security.resolve_project_access(target_pid, write=True)
                if err:
                    return err

        updated = db.update_llm_model(model_id, body)
        _audit(
            "model.update",
            user=user,
            project_id=updated.get("project_id") if updated else m_pid,
            resource_type="llm_model",
            resource_id=str(model_id),
            detail={"name": updated.get("name") if updated else existing.get("name")},
        )
        return jsonify({"model": updated})

    @app.route("/api/models/<int:model_id>/test", methods=["POST"])
    @security.require_auth
    def api_model_test(model_id: int):
        user = security.get_current_user()
        assert user is not None
        existing = db.get_llm_model(model_id)
        if not existing:
            return jsonify({"error": "模型不存在"}), 404

        m_pid = existing.get("project_id")
        if m_pid is None:
            if user.get("role") != "admin":
                return jsonify({"error": "仅系统管理员可测试全局模型"}), 403
        else:
            _, _, err = security.resolve_project_access(m_pid, write=True)
            if err:
                return err

        body = request.get_json(silent=True) or {}
        res = ai_engine.test_llm_connection(
            model_id=model_id,
            project_id=m_pid,
            override_config=body if body else None,
        )
        return jsonify(res)

    @app.route("/api/settings", methods=["GET", "POST"])
    @security.require_auth
    def api_settings():
        if request.method == "GET":
            return jsonify({"settings": db.get_all_settings()})

        user = security.get_current_user()
        assert user is not None
        if user.get("role") != "admin":
            return jsonify({"error": "仅系统管理员可修改全局设置"}), 403

        body = request.get_json(silent=True) or {}
        changed: dict[str, Any] = {}
        if "sut_version" in body and body["sut_version"] in ("v1.0", "v1.1"):
            db.set_setting("sut_version", body["sut_version"])
            changed["sut_version"] = body["sut_version"]
        if "ai_mode" in body and body["ai_mode"] in ("local", "llm"):
            db.set_setting("ai_mode", body["ai_mode"])
            changed["ai_mode"] = body["ai_mode"]
        if "llm_base_url" in body:
            val = str(body["llm_base_url"]).strip()
            db.set_setting("llm_base_url", val)
            changed["llm_base_url"] = val
        if "llm_model" in body:
            val = str(body["llm_model"]).strip()
            db.set_setting("llm_model", val)
            changed["llm_model"] = val
        if bool(body.get("clear_api_key", False)):
            db.set_llm_api_key("", clear=True)
            changed["api_key_cleared"] = True
        elif "llm_api_key" in body:
            raw_key = str(body["llm_api_key"] or "").strip()
            if not security.is_masked_secret(raw_key):
                db.set_llm_api_key(raw_key, clear=False)
                changed["api_key_updated"] = True

        _audit("settings.update", user=user, resource_type="settings", detail=changed)
        return jsonify({"settings": db.get_all_settings()})

    @app.route("/api/settings/test-llm", methods=["POST"])
    @security.require_admin
    def api_test_llm():
        body = request.get_json(silent=True) or {}
        res = ai_engine.test_llm_connection(override_config=body if body else None)
        return jsonify(res)

    # ------------------------------------------------------------------
    # Export Routes (Bearer Header or ?token= Query Param)
    # ------------------------------------------------------------------

    @app.route("/api/export/cases.xlsx")
    @security.require_auth(allow_query_token=True)
    def api_export_xlsx():
        pid, _, err = security.resolve_project_access(
            request.args.get("project_id"),
            write=False,
        )
        if err:
            return err
        cases = db.list_cases(module=request.args.get("module"), project_id=pid)
        data = report_exporter.export_cases_xlsx(cases)
        return Response(
            data,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=TestMind_Cases.xlsx"},
        )

    @app.route("/api/export/cases.md")
    @security.require_auth(allow_query_token=True)
    def api_export_md():
        pid, _, err = security.resolve_project_access(
            request.args.get("project_id"),
            write=False,
        )
        if err:
            return err
        cases = db.list_cases(module=request.args.get("module"), project_id=pid)
        md = report_exporter.export_cases_markdown(cases)
        return Response(
            md,
            mimetype="text/markdown; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=TestMind_Cases.md"},
        )

    def _load_run_export_context(run_id: int) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None, tuple[Any, int] | None]:
        run = db.get_run(run_id)
        if not run:
            return None, [], [], None, (jsonify({"error": "执行记录不存在"}), 404)
        pid, _, err = security.resolve_project_access(run["project_id"], write=False)
        if err:
            return None, [], [], None, err
        results = db.list_run_results(run_id)
        with db.get_conn() as conn:
            defects = [
                dict(d)
                for d in conn.execute(
                    "SELECT * FROM defects WHERE run_id = ? AND project_id = ? ORDER BY id ASC",
                    (run_id, pid),
                ).fetchall()
            ]
        project = db.get_project(pid)  # type: ignore[arg-type]
        return run, results, defects, project, None

    @app.route("/api/export/report/<int:run_id>.html")
    @security.require_auth(allow_query_token=True)
    def api_export_html_report(run_id: int):
        run, results, defects, project, err = _load_run_export_context(run_id)
        if err:
            return err
        html_doc = report_exporter.export_run_html(run, results, defects, project=project)  # type: ignore[arg-type]
        return Response(html_doc, mimetype="text/html; charset=utf-8")

    @app.route("/api/export/report/<int:run_id>.json")
    @security.require_auth(allow_query_token=True)
    def api_export_json_report(run_id: int):
        run, results, defects, project, err = _load_run_export_context(run_id)
        if err:
            return err
        json_doc = report_exporter.export_run_json(run, results, defects, project=project)  # type: ignore[arg-type]
        return Response(
            json_doc,
            mimetype="application/json; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename=TestMind_Report_{run_id}.json"},
        )

    @app.route("/api/export/report/<int:run_id>.md")
    @security.require_auth(allow_query_token=True)
    def api_export_md_report(run_id: int):
        run, results, defects, project, err = _load_run_export_context(run_id)
        if err:
            return err
        md_doc = report_exporter.export_run_markdown(run, results, defects, project=project)  # type: ignore[arg-type]
        return Response(
            md_doc,
            mimetype="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename=TestMind_Report_{run_id}.md"},
        )

    @app.route("/api/export/report/<int:run_id>.xlsx")
    @security.require_auth(allow_query_token=True)
    def api_export_xlsx_report(run_id: int):
        run, results, defects, project, err = _load_run_export_context(run_id)
        if err:
            return err
        xlsx_bytes = report_exporter.export_run_xlsx(run, results, defects, project=project)  # type: ignore[arg-type]
        return Response(
            xlsx_bytes,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename=TestMind_Report_{run_id}.xlsx"},
        )

    # ------------------------------------------------------------------
    # Audit Logs, Backup & Demo Control
    # ------------------------------------------------------------------

    @app.route("/api/audit-logs", methods=["GET"])
    @security.require_admin
    def api_audit_logs():
        try:
            page = _parse_int(request.args.get("page"), "page", default=1, min_val=1)
            page_size = _parse_int(request.args.get("page_size"), "page_size", default=50, min_val=1, max_val=200)
            pid = _parse_int(request.args.get("project_id"), "project_id", default=None, min_val=1)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        action = request.args.get("action")
        username = request.args.get("username")
        data = db.list_audit_logs(
            page=page,
            page_size=page_size,
            action=action,
            username=username,
            project_id=pid,
        )
        return jsonify(data)

    @app.route("/api/backup/export", methods=["GET"])
    @security.require_admin
    def api_backup_export():
        user = security.get_current_user()
        data = backup_service.export_backup()
        _audit(
            "backup.export",
            user=user,
            resource_type="backup",
            detail={"schema_version": data.get("schema_version")},
        )
        return Response(
            json.dumps(data, ensure_ascii=False, indent=2),
            mimetype="application/json; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=testmind_backup.json"},
        )

    @app.route("/api/backup/import", methods=["POST"])
    @security.require_admin
    def api_backup_import():
        user = security.get_current_user()
        payload = request.get_json(silent=True)
        if payload is None and request.files.get("file"):
            try:
                raw_text = request.files["file"].read().decode("utf-8")
                payload = json.loads(raw_text)
            except Exception as exc:
                return jsonify({"error": f"备份文件 JSON 解析失败：{exc}"}), 400
        try:
            summary = backup_service.import_backup(payload, actor_user=user)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(summary)

    @app.route("/api/demo/init-suite", methods=["POST"])
    @security.require_auth
    def api_demo_init_suite():
        """一键加载 3 大业务模块全套演示测试用例（13条覆盖等价类/边界值/异常流/安全性）。"""
        user = security.get_current_user()
        body = request.get_json(silent=True) or {}
        pid, _, err = security.resolve_project_access(body.get("project_id"), write=True)
        if err:
            return err

        all_generated: list[dict[str, Any]] = []
        for preset in db.PRESET_REQUIREMENTS:
            gen = ai_engine.generate_test_cases(
                preset["content"],
                module=preset["module"],
                techniques=ai_engine.ALL_TECHNIQUES,
                project_id=pid,
            )
            all_generated.extend(gen["cases"])

        with db._DB_LOCK:
            with db.get_conn() as conn:
                conn.execute("DELETE FROM test_cases WHERE project_id = ?", (pid,))
                conn.commit()
        saved = db.save_cases_batch(all_generated, project_id=pid)
        _audit(
            "demo.init_suite",
            user=user,
            project_id=pid,
            resource_type="test_case",
            detail={"saved_count": len(saved)},
        )
        return jsonify({"message": f"已加载 {len(saved)} 条全流程演示用例", "cases": saved})

    @app.route("/api/demo/reset", methods=["POST"])
    @security.require_admin
    def api_demo_reset():
        """一键回溯：清空用例、执行记录与缺陷单，恢复初始 0 数据状态并切回 v1.0。"""
        user = security.get_current_user()
        db.reset_demo_data()
        reset_sut_state()
        _audit("demo.reset", user=user, resource_type="system")
        return jsonify({
            "message": "已回溯至初始 0 数据状态（靶场已切回 v1.0）",
            "settings": db.get_all_settings(),
        })

    return app


def get_wsgi_app(enable_scheduler: bool = True) -> Flask:
    """惰性获取全局 WSGI 应用实例，避免模块导入时产生数据库或线程副作用。"""
    global _WSGI_APP
    with _WSGI_LOCK:
        if _WSGI_APP is None:
            _WSGI_APP = create_app(enable_scheduler=enable_scheduler)
        return _WSGI_APP


def _is_server_ready(port: int, timeout: float = 0.6) -> bool:
    """探测本地 TestMind AI 服务是否已就绪。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as resp:
            if resp.status != 200:
                return False
            return "TestMind AI" in resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return False


def _open_browser_when_ready(url: str, port: int, open_path: str = "/", max_wait: float = 10.0) -> None:
    """等待服务真正可访问后再打开浏览器，避免首开连接被拒绝。"""
    norm_path = open_path if open_path.startswith("/") else f"/{open_path}"
    deadline = time.monotonic() + max_wait
    while time.monotonic() < deadline:
        if _is_server_ready(port):
            webbrowser.open(f"{url}{norm_path}")
            return
        time.sleep(0.2)


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "--cli":
        import cli

        return cli.main(sys.argv[2:])

    port = int(os.environ.get("PORT") or os.environ.get("TESTMIND_PORT") or 5000)
    url = f"http://127.0.0.1:{port}"
    open_path = os.environ.get("TESTMIND_OPEN_PATH", "/").strip() or "/"
    if not open_path.startswith("/"):
        open_path = f"/{open_path}"

    if _is_server_ready(port):
        print("=" * 56)
        print(f"  TestMind AI 服务已在运行: {url}")
        print(f"  测试平台系统入口:    {url}/")
        print(f"  网页版 PPT 汇报入口: {url}/slides")
        print("=" * 56)
        if os.environ.get("TESTMIND_OPEN_BROWSER") == "1":
            webbrowser.open(f"{url}{open_path}")
        return 0

    flask_app = create_app(enable_scheduler=True)
    print("=" * 56)
    print("  TestMind AI 智能软件测试平台已启动")
    print(f"  测试平台系统入口:    {url}/")
    print(f"  网页版 PPT 汇报入口: {url}/slides")
    print("  [重要] 运行期间请保持此黑色窗口开启，不要关闭！")
    print("=" * 56)
    if os.environ.get("TESTMIND_OPEN_BROWSER") == "1":
        threading.Thread(
            target=_open_browser_when_ready,
            args=(url, port, open_path),
            daemon=True,
        ).start()
    flask_app.run(host="127.0.0.1", port=port, debug=False, threaded=True, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

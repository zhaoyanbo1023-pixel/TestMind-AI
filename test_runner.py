# -*- coding: utf-8 -*-
"""自动化测试执行引擎：支持多环境认证、变量提取传递、5 维断言、异步并发与内置靶场零死锁执行。"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, as_completed, wait as futures_wait
from datetime import datetime
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import requests
from flask import Flask

import db
import security
from sut_blueprint import reset_sut_state

# 保护内置靶场 sut_blueprint._ORDERS_STATE 与 reset_sut_state() 的进程内重入锁
_SUT_LOCK = threading.RLock()

_RUNNER_LOCK = threading.RLock()
_EXECUTOR: ThreadPoolExecutor | None = None
_PENDING_FUTURES: set[Future[Any]] = set()

_TEMPLATE_PATTERN = re.compile(r"\{\{([^{}]+?)\}\}")
_PATH_TOKEN_PATTERN = re.compile(r"([^.\[\]]+)|\[(\d+)\]")


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_json_safe(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, type(default)):
        return raw
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except Exception:
        return default


def _get_executor() -> ThreadPoolExecutor:
    global _EXECUTOR
    with _RUNNER_LOCK:
        if _EXECUTOR is None:
            _EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="testmind-runner")
        return _EXECUTOR


def wait_for_pending_runs(timeout: float = 10.0) -> bool:
    """等待全部后台异步执行任务完成（供测试夹具及优雅关闭调用）。"""
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        with _RUNNER_LOCK:
            pending = [f for f in _PENDING_FUTURES if not f.done()]
        if not pending:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        futures_wait(pending, timeout=remaining)


def shutdown_runner(timeout: float = 10.0) -> None:
    """等待在途任务并关闭后台线程池。"""
    global _EXECUTOR
    wait_for_pending_runs(timeout=timeout)
    with _RUNNER_LOCK:
        executor = _EXECUTOR
        _EXECUTOR = None
    if executor is not None:
        executor.shutdown(wait=True)


# ---------------------------------------------------------------------------
# Template Rendering & JSONPath Extraction
# ---------------------------------------------------------------------------


def _resolve_var_value(var_name: str, variables: dict[str, Any], unresolved: set[str] | None) -> tuple[bool, Any]:
    key = var_name.strip()
    if key == "$timestamp":
        return True, str(int(time.time()))
    if key == "$uuid":
        return True, str(uuid.uuid4())
    if key in variables:
        return True, variables[key]
    if unresolved is not None:
        unresolved.add(key)
    return False, None


def render_template(
    value: Any,
    variables: dict[str, Any],
    unresolved: set[str] | None = None,
) -> Any:
    """递归渲染 {{var}}、{{$timestamp}}、{{$uuid}}；未定义变量保留字面量并记录提示。"""
    if isinstance(value, str):
        stripped = value.strip()
        full_match = _TEMPLATE_PATTERN.fullmatch(stripped)
        if full_match and value == stripped:
            found, resolved = _resolve_var_value(full_match.group(1), variables, unresolved)
            if found:
                return resolved
            return value

        def _repl(m: re.Match[str]) -> str:
            found, resolved = _resolve_var_value(m.group(1), variables, unresolved)
            if not found:
                return m.group(0)
            return "" if resolved is None else str(resolved)

        return _TEMPLATE_PATTERN.sub(_repl, value)

    if isinstance(value, list):
        return [render_template(item, variables, unresolved) for item in value]

    if isinstance(value, dict):
        return {
            render_template(k, variables, unresolved) if isinstance(k, str) else k: render_template(
                v, variables, unresolved
            )
            for k, v in value.items()
        }

    return value


def extract_jsonpath(data: Any, path: str) -> tuple[bool, Any]:
    """支持 '$'、'$.a.b[0].c' 与点号路径 'a.b[0].c' 的 JSONPath 取值。"""
    if data is None:
        return False, None
    raw_path = (path or "$").strip()
    if raw_path in ("", "$"):
        return True, data

    if raw_path.startswith("$."):
        raw_path = raw_path[2:]
    elif raw_path.startswith("$"):
        raw_path = raw_path[1:]

    if not raw_path:
        return True, data

    tokens: list[str | int] = []
    for m in _PATH_TOKEN_PATTERN.finditer(raw_path):
        key_tok, idx_tok = m.group(1), m.group(2)
        if key_tok is not None:
            tokens.append(key_tok)
        elif idx_tok is not None:
            tokens.append(int(idx_tok))

    if not tokens:
        return False, None

    cur = data
    for tok in tokens:
        if isinstance(tok, int):
            if isinstance(cur, list) and 0 <= tok < len(cur):
                cur = cur[tok]
            else:
                return False, None
        else:
            if isinstance(cur, dict) and tok in cur:
                cur = cur[tok]
            else:
                return False, None
    return True, cur


def _extract_variables(
    extract_rules: list[Any],
    actual_status: int,
    resp_headers: dict[str, str],
    resp_json: Any,
    error_notes: list[str],
) -> dict[str, Any]:
    extracted: dict[str, Any] = {}
    if not isinstance(extract_rules, list):
        return extracted

    headers_lower = {str(k).lower(): str(v) for k, v in resp_headers.items()}
    for rule in extract_rules:
        if not isinstance(rule, dict):
            continue
        var_name = str(rule.get("var", "") or "").strip()
        if not var_name:
            continue
        source = str(rule.get("from", "json") or "json").strip().lower()
        path = str(rule.get("path", "") or rule.get("name", "") or "").strip()

        if source == "status":
            extracted[var_name] = actual_status
        elif source == "header":
            hval = headers_lower.get(path.lower())
            if hval is not None:
                extracted[var_name] = hval
            else:
                error_notes.append(f"变量提取失败({var_name})：响应头缺少 '{path}'")
        elif source in ("json", "jsonpath", "body"):
            found, val = extract_jsonpath(resp_json, path or "$")
            if found:
                extracted[var_name] = val
            else:
                error_notes.append(f"变量提取失败({var_name})：JSONPath '{path}' 未命中")
    return extracted


# ---------------------------------------------------------------------------
# URL, Headers & Auth Resolution
# ---------------------------------------------------------------------------


def _merge_query_params(url: str, extra_params: list[tuple[str, str]]) -> str:
    if not extra_params:
        return url
    parts = urlsplit(url)
    extra_qs = urlencode(extra_params)
    if parts.query:
        new_query = f"{parts.query}&{extra_qs}"
    else:
        new_query = extra_qs
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def _resolve_target_url(env_base_url: str, endpoint: str) -> tuple[str, bool, bool]:
    """返回 (full_url, is_local_flask, is_sut_target)。"""
    ep = (endpoint or "").strip() or "/"
    base = (env_base_url or "").strip()

    if ep.startswith("http://") or ep.startswith("https://"):
        parsed = urlsplit(ep)
        return ep, False, parsed.path.startswith("/sut/api")

    if base.startswith("http://") or base.startswith("https://"):
        b_parts = urlsplit(base)
        e_parts = urlsplit(ep)
        b_path = b_parts.path.rstrip("/")
        e_path = e_parts.path if e_parts.path.startswith("/") else f"/{e_parts.path}"
        if b_path and (e_path == b_path or e_path.startswith(b_path + "/")):
            joined_path = e_path
        else:
            joined_path = f"{b_path}{e_path}" if (b_path or e_path) else "/"
        if b_parts.query and e_parts.query:
            combined_query = f"{b_parts.query}&{e_parts.query}"
        else:
            combined_query = b_parts.query or e_parts.query
        full_url = urlunsplit(
            (b_parts.scheme, b_parts.netloc, joined_path, combined_query, e_parts.fragment)
        )
        return full_url, False, joined_path.startswith("/sut/api")

    # 本地 Flask test_client()
    e_parts = urlsplit(ep)
    b_path = base.rstrip("/")
    e_path = e_parts.path if e_parts.path.startswith("/") else f"/{e_parts.path}"
    if b_path and not (e_path == b_path or e_path.startswith(b_path + "/")):
        joined_path = f"{b_path}{e_path}"
    else:
        joined_path = e_path
    full_url = urlunsplit(("", "", joined_path, e_parts.query, e_parts.fragment))
    return full_url, True, joined_path.startswith("/sut/api")


def _set_header_case_insensitive(headers: dict[str, str], name: str, value: str) -> None:
    target = name.lower()
    for existing_key in [k for k in headers if k.lower() == target]:
        del headers[existing_key]
    headers[name] = value


def _redact_headers(headers: dict[str, str], extra_secrets: list[str], extra_sensitive_names: set[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in headers.items():
        kl = k.lower()
        if kl in ("authorization", "x-api-key", "api-key", "proxy-authorization") or kl in extra_sensitive_names:
            if kl == "authorization" and " " in str(v):
                scheme, rest = str(v).split(" ", 1)
                out[k] = f"{scheme} {security.mask_secret(rest.strip())}"
            else:
                out[k] = security.mask_secret(str(v))
        else:
            out[k] = security.redact_text(str(v), extra_secrets)
    return out


def _prepare_request_context(
    case: dict[str, Any],
    env: dict[str, Any],
    variables: dict[str, Any],
) -> dict[str, Any]:
    unresolved: set[str] = set()
    secret_values: list[str] = []
    sensitive_header_names: set[str] = set()

    env_base_url = str(render_template(env.get("base_url", "") or "", variables, unresolved))
    raw_endpoint = str(case.get("endpoint", "/sut/api/auth/login") or "/").strip()
    rendered_endpoint = str(render_template(raw_endpoint, variables, unresolved))
    full_url, is_local_flask, is_sut_target = _resolve_target_url(env_base_url, rendered_endpoint)

    # 1. 环境公共请求头
    headers: dict[str, str] = {}
    raw_env_headers = env.get("headers") if isinstance(env.get("headers"), dict) else _parse_json_safe(
        env.get("headers_json"), {}
    )
    if isinstance(raw_env_headers, dict):
        rendered_env_headers = render_template(raw_env_headers, variables, unresolved)
        for k, v in rendered_env_headers.items():
            _set_header_case_insensitive(headers, str(k), "" if v is None else str(v))

    # 2. 鉴权优先级：auth_override_json -> env auth -> 用例显式 headers_json
    raw_override = _parse_json_safe(case.get("auth_override_json"), {})
    rendered_override = (
        render_template(raw_override, variables, unresolved)
        if isinstance(raw_override, dict)
        else {}
    )
    override_type = str(rendered_override.get("auth_type", "inherit") or "inherit").strip().lower()

    if override_type == "none":
        eff_auth_type = "none"
        eff_auth_cfg: dict[str, Any] = {}
    elif override_type in ("bearer", "basic", "apikey"):
        eff_auth_type = override_type
        eff_auth_cfg = rendered_override
    else:
        eff_auth_type = str(env.get("auth_type", "none") or "none").strip().lower()
        raw_env_auth = env.get("auth_config") or {}
        eff_auth_cfg = (
            render_template(raw_env_auth, variables, unresolved)
            if isinstance(raw_env_auth, dict)
            else {}
        )

    if eff_auth_type == "bearer":
        token = str(eff_auth_cfg.get("token", "") or "")
        if token:
            secret_values.append(token)
            _set_header_case_insensitive(headers, "Authorization", f"Bearer {token}")
    elif eff_auth_type == "basic":
        username = str(eff_auth_cfg.get("username", "") or "")
        password = str(eff_auth_cfg.get("password", "") or "")
        if password:
            secret_values.append(password)
        if username or password:
            b64 = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
            secret_values.append(b64)
            _set_header_case_insensitive(headers, "Authorization", f"Basic {b64}")
    elif eff_auth_type == "apikey":
        loc = str(eff_auth_cfg.get("in", "header") or "header").strip().lower()
        key_name = str(eff_auth_cfg.get("name", "X-API-Key") or "X-API-Key").strip()
        key_val = str(eff_auth_cfg.get("value", "") or "")
        if key_val:
            secret_values.append(key_val)
            if loc == "query":
                full_url = _merge_query_params(full_url, [(key_name, key_val)])
            else:
                sensitive_header_names.add(key_name.lower())
                _set_header_case_insensitive(headers, key_name, key_val)

    # 3. 用例级 headers_json（大小写不敏感覆盖）
    raw_case_headers = _parse_json_safe(case.get("headers_json"), {})
    if isinstance(raw_case_headers, dict):
        rendered_case_headers = render_template(raw_case_headers, variables, unresolved)
        for k, v in rendered_case_headers.items():
            kl = str(k).lower()
            if kl in ("authorization", "x-api-key", "api-key") and v:
                secret_values.append(str(v))
            _set_header_case_insensitive(headers, str(k), "" if v is None else str(v))

    # 4. Payload 渲染
    raw_payload = case.get("payload_json", "{}")
    payload_data: Any = {}
    is_raw_text_payload = False
    if isinstance(raw_payload, (dict, list)):
        payload_data = render_template(raw_payload, variables, unresolved)
    elif isinstance(raw_payload, str) and raw_payload.strip():
        try:
            parsed_payload = json.loads(raw_payload)
            payload_data = render_template(parsed_payload, variables, unresolved)
        except json.JSONDecodeError:
            rendered_str = str(render_template(raw_payload, variables, unresolved))
            try:
                payload_data = json.loads(rendered_str)
            except json.JSONDecodeError:
                payload_data = rendered_str
                is_raw_text_payload = True

    return {
        "full_url": full_url,
        "is_local_flask": is_local_flask,
        "is_sut_target": is_sut_target,
        "headers": headers,
        "redacted_headers": _redact_headers(headers, secret_values, sensitive_header_names),
        "payload": payload_data,
        "is_raw_text_payload": is_raw_text_payload,
        "unresolved_vars": sorted(unresolved),
        "secrets": secret_values,
    }


# ---------------------------------------------------------------------------
# Multi-Dimensional Assertion Engine
# ---------------------------------------------------------------------------


def _to_number(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        try:
            return float(val.strip())
        except ValueError:
            return None
    return None


def _matches_schema_type(val: Any, expected_type: str) -> bool:
    t = (expected_type or "").strip().lower()
    if t == "object":
        return isinstance(val, dict)
    if t == "array":
        return isinstance(val, list)
    if t == "string":
        return isinstance(val, str)
    if t == "boolean":
        return isinstance(val, bool)
    if t == "integer":
        return isinstance(val, int) and not isinstance(val, bool)
    if t == "number":
        return isinstance(val, (int, float)) and not isinstance(val, bool)
    return True


def _eval_single_assertion(
    rule: dict[str, Any],
    actual_status: int,
    resp_headers: dict[str, str],
    resp_text: str,
    resp_json: Any,
    latency_ms: float,
    variables: dict[str, Any],
) -> dict[str, Any]:
    atype = str(rule.get("type", "") or "").strip().lower()
    op = str(rule.get("op", "eq") or "eq").strip().lower()
    expected = render_template(rule.get("expected"), variables)

    if atype == "status":
        passed = False
        try:
            if op == "eq":
                passed = actual_status == int(expected)
            elif op == "ne":
                passed = actual_status != int(expected)
            elif op == "in":
                exp_list = [int(x) for x in expected] if isinstance(expected, list) else [int(expected)]
                passed = actual_status in exp_list
            elif op == "lt":
                passed = actual_status < int(expected)
            elif op == "lte":
                passed = actual_status <= int(expected)
            elif op == "gt":
                passed = actual_status > int(expected)
            elif op == "gte":
                passed = actual_status >= int(expected)
        except (TypeError, ValueError):
            passed = False
        msg = (
            f"状态码断言通过 ({actual_status})"
            if passed
            else f"状态码断言失败：预期 {op} {expected}，实际 HTTP {actual_status}"
        )
        return {
            "type": "status",
            "target": "status",
            "op": op,
            "expected": expected,
            "actual": actual_status,
            "passed": passed,
            "message": msg,
        }

    if atype == "header":
        hname = str(rule.get("name") or rule.get("path") or "").strip()
        hmap = {str(k).lower(): str(v) for k, v in resp_headers.items()}
        actual = hmap.get(hname.lower())
        if "op" not in rule and expected is None:
            op = "exists"
        if op == "exists":
            passed = actual is not None
        elif actual is None:
            passed = False
        elif op == "eq":
            passed = actual == str(expected)
        elif op == "contains":
            passed = str(expected).lower() in actual.lower()
        elif op == "regex":
            try:
                passed = re.search(str(expected), actual) is not None
            except re.error:
                passed = False
        else:
            passed = False
        msg = (
            f"响应头 '{hname}' 断言通过"
            if passed
            else f"响应头 '{hname}' 断言失败：op={op}, expected={expected}, actual={actual}"
        )
        return {
            "type": "header",
            "target": hname,
            "op": op,
            "expected": expected,
            "actual": actual,
            "passed": passed,
            "message": msg,
        }

    if atype == "jsonpath":
        jpath = str(rule.get("path", "$") or "$").strip()
        found, actual = extract_jsonpath(resp_json, jpath)
        passed = False
        if op == "exists":
            passed = found
        elif op == "not_null":
            passed = found and actual is not None
        elif not found:
            passed = False
        elif op == "eq":
            passed = actual == expected
        elif op == "ne":
            passed = actual != expected
        elif op == "contains":
            if isinstance(actual, (list, dict)):
                passed = expected in actual or str(expected) in json.dumps(actual, ensure_ascii=False)
            else:
                passed = str(expected) in str(actual)
        elif op in ("gt", "gte", "lt", "lte"):
            anum, enum = _to_number(actual), _to_number(expected)
            if anum is not None and enum is not None:
                if op == "gt":
                    passed = anum > enum
                elif op == "gte":
                    passed = anum >= enum
                elif op == "lt":
                    passed = anum < enum
                else:
                    passed = anum <= enum
        elif op == "regex":
            try:
                passed = actual is not None and re.search(str(expected), str(actual)) is not None
            except re.error:
                passed = False
        elif op == "length_eq":
            try:
                passed = hasattr(actual, "__len__") and len(actual) == int(expected)
            except (TypeError, ValueError):
                passed = False
        elif op == "length_gte":
            try:
                passed = hasattr(actual, "__len__") and len(actual) >= int(expected)
            except (TypeError, ValueError):
                passed = False

        msg = (
            f"JSONPath '{jpath}' 断言通过"
            if passed
            else f"JSONPath '{jpath}' 断言失败：op={op}, expected={expected}, actual={actual if found else '<未命中>'}"
        )
        return {
            "type": "jsonpath",
            "target": jpath,
            "op": op,
            "expected": expected,
            "actual": actual if found else None,
            "passed": passed,
            "message": msg,
        }

    if atype in ("schema", "type"):
        jpath = str(rule.get("path", "$") or "$").strip()
        expected_type = str(rule.get("expected_type", "") or "").strip().lower()
        required_fields = rule.get("required_fields") or []
        found, actual = extract_jsonpath(resp_json, jpath)
        issues: list[str] = []
        if not found:
            issues.append(f"路径 '{jpath}' 未命中")
        else:
            if expected_type and not _matches_schema_type(actual, expected_type):
                issues.append(f"类型不符：预期 {expected_type}，实际 {type(actual).__name__}")
            if isinstance(required_fields, list) and required_fields:
                if not isinstance(actual, dict):
                    issues.append("目标非对象，无法校验必填字段")
                else:
                    missing = [f for f in required_fields if f not in actual]
                    if missing:
                        issues.append(f"缺少必填字段：{', '.join(map(str, missing))}")
        passed = len(issues) == 0
        msg = f"Schema '{jpath}' 校验通过" if passed else f"Schema '{jpath}' 校验失败：{'；'.join(issues)}"
        return {
            "type": "schema",
            "target": jpath,
            "op": "schema",
            "expected": {"expected_type": expected_type, "required_fields": required_fields},
            "actual": type(actual).__name__ if found else None,
            "passed": passed,
            "message": msg,
        }

    if atype == "latency_ms":
        if "op" not in rule:
            op = "lte"
        thresh = _to_number(expected)
        if thresh is None:
            passed = False
        elif op == "lt":
            passed = latency_ms < thresh
        else:
            passed = latency_ms <= thresh
        msg = (
            f"耗时断言通过 ({latency_ms}ms <= {thresh}ms)"
            if passed
            else f"响应耗时超限：实际 {latency_ms}ms，阈值 {op} {thresh}ms"
        )
        return {
            "type": "latency_ms",
            "target": "latency_ms",
            "op": op,
            "expected": expected,
            "actual": latency_ms,
            "passed": passed,
            "message": msg,
        }

    if atype == "body_contains":
        exp_str = str(expected or "").strip()
        passed = exp_str.lower() in resp_text.lower()
        msg = (
            f"响应包含关键字 '{exp_str}'"
            if passed
            else f"响应体缺少预期关键字 '{exp_str}'"
        )
        return {
            "type": "body_contains",
            "target": "body",
            "op": "contains",
            "expected": exp_str,
            "actual": resp_text[:200],
            "passed": passed,
            "message": msg,
        }

    return {
        "type": atype or "unknown",
        "target": "",
        "op": op,
        "expected": expected,
        "actual": None,
        "passed": False,
        "message": f"不支持的断言类型：{atype}",
    }


def evaluate_assertions(
    case: dict[str, Any],
    actual_status: int,
    resp_headers: dict[str, str],
    resp_text: str,
    resp_json: Any,
    latency_ms: float,
    variables: dict[str, Any] | None = None,
) -> tuple[bool, list[dict[str, Any]], list[str]]:
    """执行多维度断言或回退到 expected_status + expected_contains。"""
    vars_ctx = variables or {}
    expected_status = int(case.get("expected_status", 200))
    expected_contains = str(case.get("expected_contains", "") or "").strip()
    assertions = _parse_json_safe(case.get("assertions_json"), [])
    if not isinstance(assertions, list):
        assertions = []

    details: list[dict[str, Any]] = []
    if not assertions:
        st_detail = _eval_single_assertion(
            {"type": "status", "op": "eq", "expected": expected_status},
            actual_status,
            resp_headers,
            resp_text,
            resp_json,
            latency_ms,
            vars_ctx,
        )
        if not st_detail["passed"]:
            st_detail["message"] = f"状态码不符：预期 HTTP {expected_status}，实际返回 HTTP {actual_status}"
        details.append(st_detail)
        if expected_contains:
            details.append(
                _eval_single_assertion(
                    {"type": "body_contains", "expected": expected_contains},
                    actual_status,
                    resp_headers,
                    resp_text,
                    resp_json,
                    latency_ms,
                    vars_ctx,
                )
            )
    else:
        has_status_rule = any(
            isinstance(r, dict) and str(r.get("type", "")).strip().lower() == "status"
            for r in assertions
        )
        if not has_status_rule:
            st_detail = _eval_single_assertion(
                {"type": "status", "op": "eq", "expected": expected_status},
                actual_status,
                resp_headers,
                resp_text,
                resp_json,
                latency_ms,
                vars_ctx,
            )
            if not st_detail["passed"]:
                st_detail["message"] = f"状态码不符：预期 HTTP {expected_status}，实际返回 HTTP {actual_status}"
            details.append(st_detail)

        for rule in assertions:
            if isinstance(rule, dict):
                details.append(
                    _eval_single_assertion(
                        rule,
                        actual_status,
                        resp_headers,
                        resp_text,
                        resp_json,
                        latency_ms,
                        vars_ctx,
                    )
                )

    failures = [d["message"] for d in details if not d.get("passed")]
    return len(failures) == 0, details, failures


# ---------------------------------------------------------------------------
# Single Case Execution
# ---------------------------------------------------------------------------


def _execute_single(
    flask_app: Flask,
    case: dict[str, Any],
    env: dict[str, Any],
    variables: dict[str, Any],
    *,
    project_id: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    method = str(case.get("method", "POST") or "POST").upper()
    ctx = _prepare_request_context(case, env, variables)
    full_url: str = ctx["full_url"]
    headers: dict[str, str] = ctx["headers"]
    payload = ctx["payload"]
    secrets: list[str] = ctx["secrets"]

    timeout_ms = int(case.get("timeout_ms", 10000) or 10000)
    timeout_sec = max(0.5, timeout_ms / 1000.0)

    error_notes: list[str] = []
    if ctx["unresolved_vars"]:
        vars_formatted = ", ".join(f"{{{{{v}}}}}" for v in ctx["unresolved_vars"])
        error_notes.append(f"未定义模板变量（保留原样）：{vars_formatted}")

    start = time.perf_counter()
    actual_status = 0
    resp_text = ""
    resp_headers: dict[str, str] = {}
    req_error = ""

    content_type = next(
        (v for k, v in headers.items() if k.lower() == "content-type"), ""
    ).lower()
    is_form = "application/x-www-form-urlencoded" in content_type

    try:
        if ctx["is_local_flask"]:
            client = flask_app.test_client()
            open_kwargs: dict[str, Any] = {"method": method, "headers": headers}
            if method not in ("GET", "DELETE"):
                if ctx["is_raw_text_payload"]:
                    open_kwargs["data"] = str(payload)
                elif is_form and isinstance(payload, dict):
                    open_kwargs["data"] = payload
                else:
                    open_kwargs["json"] = payload
            resp = client.open(full_url, **open_kwargs)
            actual_status = int(resp.status_code)
            resp_text = resp.get_data(as_text=True)
            resp_headers = {str(k): str(v) for k, v in resp.headers.items()}
        else:
            req_kwargs: dict[str, Any] = {
                "method": method,
                "url": full_url,
                "headers": headers,
                "timeout": timeout_sec,
            }
            if method not in ("GET", "DELETE"):
                if ctx["is_raw_text_payload"]:
                    req_kwargs["data"] = str(payload)
                elif is_form and isinstance(payload, dict):
                    req_kwargs["data"] = payload
                else:
                    req_kwargs["json"] = payload
            resp = requests.request(**req_kwargs)
            actual_status = int(resp.status_code)
            resp_text = resp.text[:4000]
            resp_headers = {str(k): str(v) for k, v in resp.headers.items()}
    except Exception as exc:
        safe_exc = security.redact_text(str(exc), secrets)
        req_error = f"请求执行异常：{safe_exc}"
        error_notes.append(req_error)
        resp_text = json.dumps({"error": safe_exc}, ensure_ascii=False)

    latency_ms = round((time.perf_counter() - start) * 1000, 2)

    resp_json: Any = None
    if resp_text:
        try:
            resp_json = json.loads(resp_text)
        except Exception:
            resp_json = None

    extract_rules = _parse_json_safe(case.get("extract_rules_json"), [])
    extracted_vars = _extract_variables(
        extract_rules, actual_status, resp_headers, resp_json, error_notes
    )

    assert_ok, assertion_details, failure_msgs = evaluate_assertions(
        case,
        actual_status,
        resp_headers,
        resp_text,
        resp_json,
        latency_ms,
        variables,
    )

    reasons: list[str] = []
    if req_error:
        reasons.append(req_error)
    reasons.extend(failure_msgs)
    passed = (len(reasons) == 0) and assert_ok

    req_json_str = (
        str(payload)
        if ctx["is_raw_text_payload"]
        else json.dumps(payload, ensure_ascii=False)
    )
    redacted_url = security.redact_text(full_url, secrets)
    error_log = security.redact_text("\n".join(error_notes), secrets)
    failure_reason = security.redact_text("；".join(reasons), secrets)

    result = {
        "project_id": int(project_id),
        "case_id": case.get("id"),
        "case_code": case.get("case_code", "TC-000"),
        "case_title": case.get("title", ""),
        "category": case.get("category", "等价类划分"),
        "priority": case.get("priority", "P1"),
        "method": method,
        "endpoint": redacted_url,
        "request_json": security.redact_text(req_json_str, secrets),
        "request_headers_json": json.dumps(ctx["redacted_headers"], ensure_ascii=False),
        "actual_status": actual_status,
        "expected_status": int(case.get("expected_status", 200)),
        "response_json": resp_text,
        "response_headers_json": json.dumps(resp_headers, ensure_ascii=False),
        "extracted_vars_json": json.dumps(extracted_vars, ensure_ascii=False),
        "assertion_details_json": json.dumps(assertion_details, ensure_ascii=False),
        "passed": 1 if passed else 0,
        "failure_reason": failure_reason,
        "error_log": error_log,
        "latency_ms": latency_ms,
    }
    return result, extracted_vars


# ---------------------------------------------------------------------------
# Suite Execution, Queued Runs & Async Worker
# ---------------------------------------------------------------------------


def _select_cases(
    project_id: int,
    module: str | None,
    case_ids: list[int] | None,
) -> list[dict[str, Any]]:
    mod = module if (module and module != "全部模块") else None
    all_cases = db.list_cases(module=mod, project_id=project_id)
    if case_ids:
        id_set = {int(cid) for cid in case_ids}
        return [c for c in all_cases if int(c["id"]) in id_set]
    return all_cases


def _resolve_environment(project_id: int, env_id: int | None) -> dict[str, Any]:
    env: dict[str, Any] | None = None
    if env_id is not None:
        candidate = db.get_environment(int(env_id), include_secret=True)
        if candidate and int(candidate["project_id"]) == int(project_id):
            env = candidate
    if env is None:
        env = db.get_default_environment(int(project_id), include_secret=True)
    if env is None:
        env = {
            "id": None,
            "project_id": int(project_id),
            "name": "内置靶场环境",
            "base_url": "",
            "variables": {},
            "headers": {},
            "auth_type": "none",
            "auth_config": {},
        }
    return env


def _has_nonempty_extract_rules(cases: list[dict[str, Any]]) -> bool:
    for c in cases:
        rules = _parse_json_safe(c.get("extract_rules_json"), [])
        if isinstance(rules, list) and len(rules) > 0:
            return True
    return False


def _is_sut_batch(cases: list[dict[str, Any]], env: dict[str, Any]) -> bool:
    base_url = str(env.get("base_url", "") or "")
    for c in cases:
        ep = str(c.get("endpoint", "") or "")
        _, is_local, is_sut = _resolve_target_url(base_url, ep)
        if is_local and is_sut:
            return True
    return False


def _collect_env_secrets(env: dict[str, Any]) -> list[str]:
    cfg = env.get("auth_config") or {}
    secrets: list[str] = []
    if isinstance(cfg, dict):
        for k in ("token", "password", "value"):
            v = cfg.get(k)
            if v:
                secrets.append(str(v))
    return secrets


def create_queued_run(
    *,
    project_id: int = 1,
    env_id: int | None = None,
    module: str = "全部模块",
    case_ids: list[int] | None = None,
    concurrency: int = 1,
    trigger_type: str = "manual",
    triggered_by: str = "",
) -> dict[str, Any]:
    """创建 queued 状态的执行记录，供异步执行与进度查询。"""
    pid = int(project_id)
    cases = _select_cases(pid, module, case_ids)
    if not cases:
        return {"error": "当前没有可执行的测试用例，请先在「AI 用例工坊」生成用例或加载演示套件。"}

    env = _resolve_environment(pid, env_id)
    sut_version = db.get_setting("sut_version", "v1.0")
    mod_label = module if (module and module != "全部模块") else "全部模块"
    eff_conc = max(1, min(10, int(concurrency or 1)))
    now = _now_str()
    total = len(cases)

    with db._DB_LOCK:
        with db.get_conn() as conn:
            run_code = db.next_code("test_runs", "RUN", conn=conn)
            cur = conn.execute(
                """
                INSERT INTO test_runs (
                    project_id, env_id, env_name, run_code, sut_version, module,
                    status, progress_total, progress_done, total, passed, failed,
                    pass_rate, duration_ms, trigger_type, triggered_by, concurrency,
                    error_message, created_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, 0, ?, 0, 0, 0.0, 0.0, ?, ?, ?, '', ?, '')
                """,
                (
                    pid,
                    env.get("id"),
                    env.get("name", "内置靶场环境"),
                    run_code,
                    sut_version,
                    mod_label,
                    total,
                    total,
                    trigger_type or "manual",
                    triggered_by or "",
                    eff_conc,
                    now,
                ),
            )
            rid = int(cur.lastrowid)
            conn.commit()
            row = conn.execute("SELECT * FROM test_runs WHERE id = ?", (rid,)).fetchone()
    run_dict = dict(row)
    return {"run": run_dict, "run_id": rid}


def _mark_run_failed(run_id: int, error_message: str, secrets: list[str] | None = None) -> None:
    safe_msg = security.redact_text(error_message, secrets)
    now = _now_str()
    try:
        with db._DB_LOCK:
            with db.get_conn() as conn:
                conn.execute(
                    """
                    UPDATE test_runs
                    SET status = 'failed', error_message = ?, finished_at = ?
                    WHERE id = ?
                    """,
                    (safe_msg, now, int(run_id)),
                )
                conn.commit()
    except Exception:
        pass


def _increment_run_progress(run_id: int) -> None:
    try:
        with db._DB_LOCK:
            with db.get_conn() as conn:
                conn.execute(
                    "UPDATE test_runs SET progress_done = progress_done + 1 WHERE id = ?",
                    (int(run_id),),
                )
                conn.commit()
    except Exception:
        pass


def _execute_suite_sync(
    flask_app: Flask,
    *,
    project_id: int = 1,
    env_id: int | None = None,
    module: str = "全部模块",
    case_ids: list[int] | None = None,
    concurrency: int = 1,
    trigger_type: str = "manual",
    triggered_by: str = "",
    run_id: int | None = None,
) -> dict[str, Any]:
    pid = int(project_id)
    cases = _select_cases(pid, module, case_ids)
    if not cases:
        if run_id is not None:
            _mark_run_failed(run_id, "当前没有可执行的测试用例")
        return {"error": "当前没有可执行的测试用例，请先在「AI 用例工坊」生成用例或加载演示套件。"}

    env = _resolve_environment(pid, env_id)
    env_secrets = _collect_env_secrets(env)
    sut_version = db.get_setting("sut_version", "v1.0")
    mod_label = module if (module and module != "全部模块") else "全部模块"

    requested_conc = max(1, min(10, int(concurrency or 1)))
    has_extract = _has_nonempty_extract_rules(cases)
    downgrade_note = ""
    if requested_conc > 1 and has_extract:
        effective_conc = 1
        downgrade_note = "检测到用例存在变量提取依赖(extract_rules_json)，已自动降级为串行顺序执行(concurrency=1)"
    else:
        effective_conc = requested_conc

    total = len(cases)
    now = _now_str()

    if run_id is None:
        with db._DB_LOCK:
            with db.get_conn() as conn:
                run_code = db.next_code("test_runs", "RUN", conn=conn)
                cur = conn.execute(
                    """
                    INSERT INTO test_runs (
                        project_id, env_id, env_name, run_code, sut_version, module,
                        status, progress_total, progress_done, total, passed, failed,
                        pass_rate, duration_ms, trigger_type, triggered_by, concurrency,
                        error_message, created_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, 0, ?, 0, 0, 0.0, 0.0, ?, ?, ?, ?, ?, '')
                    """,
                    (
                        pid,
                        env.get("id"),
                        env.get("name", "内置靶场环境"),
                        run_code,
                        sut_version,
                        mod_label,
                        total,
                        total,
                        trigger_type or "manual",
                        triggered_by or "",
                        effective_conc,
                        downgrade_note,
                        now,
                    ),
                )
                run_id = int(cur.lastrowid)
                conn.commit()
    else:
        with db._DB_LOCK:
            with db.get_conn() as conn:
                conn.execute(
                    """
                    UPDATE test_runs
                    SET status = 'running', progress_total = ?, progress_done = 0,
                        concurrency = ?, error_message = ?
                    WHERE id = ?
                    """,
                    (total, effective_conc, downgrade_note, int(run_id)),
                )
                conn.commit()

    try:
        initial_vars: dict[str, Any] = {}
        raw_env_vars = env.get("variables") if isinstance(env.get("variables"), dict) else _parse_json_safe(
            env.get("variables_json"), {}
        )
        if isinstance(raw_env_vars, dict):
            initial_vars.update(raw_env_vars)

        is_sut_target = _is_sut_batch(cases, env)
        results: list[dict[str, Any]] = []
        t0 = time.perf_counter()

        def _run_sequential(target_cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
            runtime_vars = dict(initial_vars)
            seq_results: list[dict[str, Any]] = []
            for c in target_cases:
                res, extracted = _execute_single(
                    flask_app, c, env, runtime_vars, project_id=pid
                )
                if extracted:
                    runtime_vars.update(extracted)
                seq_results.append(res)
                _increment_run_progress(int(run_id))
            return seq_results

        if is_sut_target:
            with _SUT_LOCK:
                reset_sut_state()
                if effective_conc <= 1 or len(cases) == 1:
                    results = _run_sequential(cases)
                else:
                    # 涉及内置靶场时在 _SUT_LOCK 保护下串行访问靶场路由，避免竞态修改 _ORDERS_STATE
                    results = _run_sequential(cases)
        else:
            if effective_conc <= 1 or len(cases) == 1:
                results = _run_sequential(cases)
            else:
                ordered: list[dict[str, Any] | None] = [None] * len(cases)
                with ThreadPoolExecutor(max_workers=effective_conc, thread_name_prefix="testmind-case") as pool:
                    future_to_idx = {
                        pool.submit(
                            _execute_single,
                            flask_app,
                            c,
                            env,
                            dict(initial_vars),
                            project_id=pid,
                        ): idx
                        for idx, c in enumerate(cases)
                    }
                    for fut in as_completed(future_to_idx):
                        idx = future_to_idx[fut]
                        res, _ = fut.result()
                        ordered[idx] = res
                        _increment_run_progress(int(run_id))
                results = [r for r in ordered if r is not None]

        total_ms = round((time.perf_counter() - t0) * 1000, 2)
        passed = sum(1 for r in results if r["passed"] == 1)
        failed = total - passed
        pass_rate = round(passed / total * 100, 1) if total else 0.0
        finished_at = _now_str()

        saved_results: list[dict[str, Any]] = []
        with db._DB_LOCK:
            with db.get_conn() as conn:
                for r in results:
                    rcur = conn.execute(
                        """
                        INSERT INTO run_results (
                            project_id, run_id, case_id, case_code, case_title, category, priority,
                            method, endpoint, request_json, request_headers_json,
                            actual_status, expected_status, response_json, response_headers_json,
                            extracted_vars_json, assertion_details_json,
                            passed, failure_reason, error_log, latency_ms
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            pid,
                            run_id,
                            r["case_id"],
                            r["case_code"],
                            r["case_title"],
                            r["category"],
                            r["priority"],
                            r["method"],
                            r["endpoint"],
                            r["request_json"],
                            r["request_headers_json"],
                            r["actual_status"],
                            r["expected_status"],
                            r["response_json"],
                            r["response_headers_json"],
                            r["extracted_vars_json"],
                            r["assertion_details_json"],
                            r["passed"],
                            r["failure_reason"],
                            r["error_log"],
                            r["latency_ms"],
                        ),
                    )
                    r["id"] = int(rcur.lastrowid)
                    r["run_id"] = int(run_id)
                    saved_results.append(r)

                conn.execute(
                    """
                    UPDATE test_runs
                    SET status = 'completed', progress_total = ?, progress_done = ?,
                        total = ?, passed = ?, failed = ?, pass_rate = ?, duration_ms = ?,
                        error_message = ?, finished_at = ?
                    WHERE id = ?
                    """,
                    (
                        total,
                        total,
                        total,
                        passed,
                        failed,
                        pass_rate,
                        total_ms,
                        security.redact_text(downgrade_note, env_secrets),
                        finished_at,
                        int(run_id),
                    ),
                )

                # 若在 v1.1 针对内置 /sut/api/* 靶场全量通过，仅核销当前项目对应 open 缺陷
                if sut_version == "v1.1" and failed == 0 and is_sut_target:
                    passed_codes = [r["case_code"] for r in saved_results if r.get("case_code")]
                    if passed_codes:
                        placeholders = ",".join("?" for _ in passed_codes)
                        conn.execute(
                            f"UPDATE defects SET status = 'verified', updated_at = ? "
                            f"WHERE project_id = ? AND status = 'open' AND case_code IN ({placeholders})",
                            [finished_at, pid] + passed_codes,
                        )
                conn.commit()
                run_row = conn.execute("SELECT * FROM test_runs WHERE id = ?", (int(run_id),)).fetchone()

        return {
            "run": dict(run_row),
            "results": saved_results,
        }
    except Exception as exc:
        _mark_run_failed(int(run_id), f"执行器异常：{exc}", env_secrets)
        raise


def _async_worker(
    flask_app: Flask,
    *,
    project_id: int,
    env_id: int | None,
    module: str,
    case_ids: list[int] | None,
    concurrency: int,
    trigger_type: str,
    triggered_by: str,
    run_id: int,
) -> dict[str, Any]:
    try:
        return _execute_suite_sync(
            flask_app,
            project_id=project_id,
            env_id=env_id,
            module=module,
            case_ids=case_ids,
            concurrency=concurrency,
            trigger_type=trigger_type,
            triggered_by=triggered_by,
            run_id=run_id,
        )
    except Exception as exc:
        _mark_run_failed(run_id, f"后台异步执行失败：{exc}")
        return {"error": security.redact_text(str(exc)), "run_id": run_id}


def submit_async_run(
    flask_app: Flask,
    *,
    project_id: int = 1,
    env_id: int | None = None,
    module: str = "全部模块",
    case_ids: list[int] | None = None,
    concurrency: int = 1,
    trigger_type: str = "manual",
    triggered_by: str = "",
    run_id: int | None = None,
) -> dict[str, Any]:
    """创建 queued 记录并提交至后台 ThreadPoolExecutor 执行。"""
    if run_id is None:
        queued = create_queued_run(
            project_id=project_id,
            env_id=env_id,
            module=module,
            case_ids=case_ids,
            concurrency=concurrency,
            trigger_type=trigger_type,
            triggered_by=triggered_by,
        )
        if "error" in queued:
            return queued
        run_dict = queued["run"]
        rid = int(queued["run_id"])
    else:
        rid = int(run_id)
        run_dict = db.get_run(rid) or {"id": rid}

    executor = _get_executor()
    future = executor.submit(
        _async_worker,
        flask_app,
        project_id=int(project_id),
        env_id=env_id,
        module=module,
        case_ids=case_ids,
        concurrency=concurrency,
        trigger_type=trigger_type,
        triggered_by=triggered_by,
        run_id=rid,
    )
    with _RUNNER_LOCK:
        _PENDING_FUTURES.add(future)

    def _cleanup(f: Future[Any]) -> None:
        with _RUNNER_LOCK:
            _PENDING_FUTURES.discard(f)

    future.add_done_callback(_cleanup)
    return {"run": run_dict, "run_id": rid}


def execute_suite(
    flask_app: Flask,
    *,
    project_id: int = 1,
    env_id: int | None = None,
    module: str = "全部模块",
    case_ids: list[int] | None = None,
    concurrency: int = 1,
    trigger_type: str = "manual",
    triggered_by: str = "",
    async_mode: bool = False,
    run_id: int | None = None,
) -> dict[str, Any]:
    """统一测试套件执行入口：支持同步/异步、并发控制、环境鉴权、变量传递与 5 维断言。"""
    if async_mode:
        return submit_async_run(
            flask_app,
            project_id=project_id,
            env_id=env_id,
            module=module,
            case_ids=case_ids,
            concurrency=concurrency,
            trigger_type=trigger_type,
            triggered_by=triggered_by,
            run_id=run_id,
        )
    return _execute_suite_sync(
        flask_app,
        project_id=project_id,
        env_id=env_id,
        module=module,
        case_ids=case_ids,
        concurrency=concurrency,
        trigger_type=trigger_type,
        triggered_by=triggered_by,
        run_id=run_id,
    )


def execute_cases(
    app: Flask,
    case_ids: list[int] | None = None,
    module: str | None = None,
) -> dict[str, Any]:
    """兼容旧版调用签名。"""
    return execute_suite(
        app,
        project_id=1,
        module=module or "全部模块",
        case_ids=case_ids,
    )

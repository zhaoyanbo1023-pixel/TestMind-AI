# -*- coding: utf-8 -*-
"""双引擎 AI 核心：多模型管理、密钥脱敏、上下文增强用例生成与故障诊断（支持本地智能兜底）。"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import requests

import db
import security

ALL_TECHNIQUES = ["等价类划分", "边界值分析", "异常流测试", "安全性测试"]


def _safe_get_llm_model(model_id: int) -> dict[str, Any] | None:
    try:
        return db.get_llm_model(int(model_id), include_secret=True)
    except Exception:
        return None


def _safe_get_effective_llm_model(project_id: int | None) -> dict[str, Any] | None:
    try:
        return db.get_effective_llm_model(project_id)
    except Exception:
        return None


def _safe_get_setting(key: str, default: str = "") -> str:
    try:
        return db.get_setting(key, default)
    except Exception:
        return default


def _resolve_llm_config(
    *,
    project_id: int | None = None,
    model_id: int | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """
    按 SPEC §5 解析大模型配置：
    - 若显式传入 model_id：校验存在、已启用、且属于 project_id 或全局（project_id IS NULL）。
    - 若未传入 model_id：
      1) 项目默认启用模型（db.get_effective_llm_model(project_id)）
      2) 全局默认启用模型（db.get_effective_llm_model 内部处理）
      3) 兼容旧版 settings（ai_mode == 'llm' + llm_base_url + llm_model + llm_api_key）
      4) 本地智能兜底引擎
    """
    if model_id is not None:
        try:
            mid = int(model_id)
        except (TypeError, ValueError):
            return None, "指定模型 ID 无效，已自动降级至本地智能引擎"

        m = _safe_get_llm_model(mid)
        if not m:
            return None, f"指定模型（ID={mid}）不存在，已自动降级至本地智能引擎"
        if int(m.get("is_enabled", 0)) != 1:
            return None, f"指定模型（{m.get('name') or mid}）已禁用，已自动降级至本地智能引擎"

        m_pid = m.get("project_id")
        if m_pid is not None and project_id is not None and int(m_pid) != int(project_id):
            return None, "指定模型不属于当前项目，已自动降级至本地智能引擎"

        base_url = str(m.get("base_url") or "").strip()
        api_key = str(m.get("api_key") or "").strip()
        model_name = str(m.get("model_name") or "").strip() or "deepseek-chat"
        if not base_url or not api_key:
            return None, f"指定模型（{m.get('name') or model_name}）未配置完整的 Base URL 或 API Key，已自动降级至本地智能引擎"
        return {
            "base_url": base_url,
            "api_key": api_key,
            "model_name": model_name,
            "source": "llm_models",
            "model_id": int(m["id"]),
        }, ""

    eff = _safe_get_effective_llm_model(project_id)
    if eff:
        base_url = str(eff.get("base_url") or "").strip()
        api_key = str(eff.get("api_key") or "").strip()
        model_name = str(eff.get("model_name") or "").strip() or "deepseek-chat"
        if base_url and api_key:
            return {
                "base_url": base_url,
                "api_key": api_key,
                "model_name": model_name,
                "source": "llm_models",
                "model_id": int(eff["id"]),
            }, ""

    ai_mode = _safe_get_setting("ai_mode", "local")
    api_key = _safe_get_setting("llm_api_key", "").strip()
    base_url = _safe_get_setting("llm_base_url", "https://api.deepseek.com/v1").strip()
    model_name = _safe_get_setting("llm_model", "deepseek-chat").strip() or "deepseek-chat"

    if ai_mode == "llm":
        if base_url and api_key:
            return {
                "base_url": base_url,
                "api_key": api_key,
                "model_name": model_name,
                "source": "settings",
                "model_id": None,
            }, ""
        return None, "大模型配置缺少有效的 Base URL 或 API Key，已自动降级至本地智能引擎"

    if eff:
        return None, f"默认模型（{eff.get('name') or eff.get('model_name')}）未配置有效的 Base URL 或 API Key，已自动降级至本地智能引擎"

    return None, "当前为本地智能引擎模式"


def _call_openai_compatible(
    system_prompt: str,
    user_prompt: str,
    *,
    project_id: int | None = None,
    model_id: int | None = None,
) -> tuple[str | None, str]:
    """调用任意 OpenAI 兼容接口（DeepSeek / 通义千问 / OpenAI 等），失败时脱敏原因并降级。"""
    cfg, reason = _resolve_llm_config(project_id=project_id, model_id=model_id)
    if not cfg:
        return None, reason

    api_key = cfg["api_key"]
    url = f"{cfg['base_url'].rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    body = {
        "model": cfg["model_name"],
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    try:
        resp = requests.post(url, headers=headers, json=body, timeout=25)
        if resp.status_code != 200:
            snippet = security.redact_text(resp.text[:160], [api_key])
            return None, f"大模型接口返回 HTTP {resp.status_code}（{snippet}），已自动切换本地智能引擎"
        content = resp.json()["choices"][0]["message"]["content"]
        return content, ""
    except Exception as exc:
        safe_err = security.redact_text(str(exc), [api_key])
        return None, f"大模型调用异常（{type(exc).__name__}: {safe_err}），已自动降级至本地智能引擎"


def _extract_json_block(text: str) -> Any:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence:
        text = fence.group(1).strip()
    return json.loads(text)


def test_llm_connection(
    model_id: int | None = None,
    *,
    project_id: int | None = None,
    override_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """测试大模型 /chat/completions 连通性，并严格脱敏所有错误信息中的 API Key。"""
    base_url = ""
    api_key = ""
    model_name = ""

    if model_id is not None:
        m = _safe_get_llm_model(int(model_id))
        if not m:
            return {"ok": False, "latency_ms": 0, "model": "", "message": f"模型不存在（ID={model_id}）"}
        m_pid = m.get("project_id")
        if m_pid is not None and project_id is not None and int(m_pid) != int(project_id):
            return {"ok": False, "latency_ms": 0, "model": str(m.get("model_name") or ""), "message": "无权测试其他项目的模型"}
        if int(m.get("is_enabled", 1)) != 1 and not override_config:
            return {"ok": False, "latency_ms": 0, "model": str(m.get("model_name") or ""), "message": "该模型已禁用"}
        base_url = str(m.get("base_url") or "").strip()
        api_key = str(m.get("api_key") or "").strip()
        model_name = str(m.get("model_name") or "").strip() or "deepseek-chat"
    elif override_config is None:
        eff = _safe_get_effective_llm_model(project_id)
        if eff and eff.get("base_url") and eff.get("api_key"):
            base_url = str(eff.get("base_url") or "").strip()
            api_key = str(eff.get("api_key") or "").strip()
            model_name = str(eff.get("model_name") or "").strip() or "deepseek-chat"
        else:
            base_url = _safe_get_setting("llm_base_url", "").strip()
            api_key = _safe_get_setting("llm_api_key", "").strip()
            model_name = _safe_get_setting("llm_model", "deepseek-chat").strip() or "deepseek-chat"

    if isinstance(override_config, dict):
        if "base_url" in override_config or "llm_base_url" in override_config:
            base_url = str(override_config.get("base_url") or override_config.get("llm_base_url") or "").strip()
        if "model_name" in override_config or "model" in override_config or "llm_model" in override_config:
            model_name = str(
                override_config.get("model_name")
                or override_config.get("model")
                or override_config.get("llm_model")
                or ""
            ).strip()
        elif not model_name:
            model_name = _safe_get_setting("llm_model", "deepseek-chat").strip() or "deepseek-chat"

        if "api_key" in override_config or "llm_api_key" in override_config:
            raw_override_key = override_config.get("api_key") if "api_key" in override_config else override_config.get("llm_api_key")
            raw_key_str = str(raw_override_key or "").strip()
            if "****" in raw_key_str:
                if model_id is None:
                    api_key = _safe_get_setting("llm_api_key", "").strip()
            elif raw_key_str or model_id is None:
                api_key = raw_key_str

    if not api_key or not base_url:
        return {
            "ok": False,
            "latency_ms": 0,
            "model": model_name,
            "message": "请填写完整的 Base URL 和 API Key",
        }

    url = f"{base_url.rstrip('/')}/chat/completions"
    start = time.perf_counter()
    try:
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": model_name or "deepseek-chat",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "回复 OK"}],
            },
            timeout=12,
        )
        ms = int(round((time.perf_counter() - start) * 1000))
        if resp.status_code == 200:
            return {
                "ok": True,
                "latency_ms": ms,
                "model": model_name,
                "message": f"连通性测试成功（{model_name}）",
            }
        safe_body = security.redact_text(resp.text[:160], [api_key])
        return {
            "ok": False,
            "latency_ms": ms,
            "model": model_name,
            "message": f"接口返回 HTTP {resp.status_code}：{safe_body}",
        }
    except Exception as exc:
        ms = int(round((time.perf_counter() - start) * 1000))
        safe_err = security.redact_text(str(exc), [api_key])
        return {
            "ok": False,
            "latency_ms": ms,
            "model": model_name,
            "message": f"连接失败：{safe_err}",
        }


def _to_json_str(value: Any, default: str) -> str:
    if value is None:
        return default
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else default
    return json.dumps(value, ensure_ascii=False)


def _sample_from_schema(schema: Any, depth: int = 0) -> Any:
    if depth > 4 or not isinstance(schema, dict):
        return "sample"
    if "example" in schema:
        return schema["example"]
    if "default" in schema:
        return schema["default"]
    if "enum" in schema and isinstance(schema["enum"], list) and schema["enum"]:
        return schema["enum"][0]

    schema_type = schema.get("type")
    if schema_type == "object" or "properties" in schema:
        props = schema.get("properties") or {}
        if not isinstance(props, dict):
            return {}
        return {k: _sample_from_schema(v, depth + 1) for k, v in props.items()}
    if schema_type == "array":
        items = schema.get("items") or {}
        return [_sample_from_schema(items, depth + 1)]
    if schema_type == "integer":
        return int(schema.get("minimum", 1))
    if schema_type == "number":
        return float(schema.get("minimum", 10.0))
    if schema_type == "boolean":
        return True
    return "sample_text"


def _extract_spec_payload(endpoint_spec: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(endpoint_spec, dict) or not endpoint_spec:
        return None
    if isinstance(endpoint_spec.get("sample_payload"), dict):
        return dict(endpoint_spec["sample_payload"])
    for key in ("schema", "request_schema", "body_schema"):
        sch = endpoint_spec.get(key)
        if isinstance(sch, dict) and sch:
            sampled = _sample_from_schema(sch)
            if isinstance(sampled, dict):
                return sampled
    params = endpoint_spec.get("params") or endpoint_spec.get("query_params")
    if isinstance(params, dict) and params:
        out: dict[str, Any] = {}
        for k, v in params.items():
            if isinstance(v, dict):
                out[k] = _sample_from_schema(v)
            else:
                out[k] = v
        return out
    if isinstance(params, list) and params:
        out = {}
        for item in params:
            if isinstance(item, dict) and item.get("name"):
                out[str(item["name"])] = item.get("example") or _sample_from_schema(item.get("schema") or item)
        if out:
            return out
    return None


def _extract_spec_headers(endpoint_spec: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(endpoint_spec, dict):
        return {}
    raw = endpoint_spec.get("headers")
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    return {}


def _build_spec_assertions(
    endpoint_spec: dict[str, Any] | None,
    expected_status: int,
    expected_contains: str = "",
) -> list[dict[str, Any]]:
    if not isinstance(endpoint_spec, dict) or not endpoint_spec:
        return []
    assertions: list[dict[str, Any]] = [
        {"type": "status", "op": "eq", "expected": int(expected_status)}
    ]
    if expected_status < 400:
        resp_schema = endpoint_spec.get("response_schema")
        req_fields: list[str] = []
        if isinstance(resp_schema, dict):
            if isinstance(resp_schema.get("required"), list):
                req_fields = [str(f) for f in resp_schema["required"]]
            elif isinstance(resp_schema.get("required_fields"), list):
                req_fields = [str(f) for f in resp_schema["required_fields"]]
            elif isinstance(resp_schema.get("properties"), dict):
                req_fields = [str(k) for k in list(resp_schema["properties"].keys())[:5]]
        elif isinstance(endpoint_spec.get("required_fields"), list) and expected_status == 200:
            req_fields = []
        if req_fields:
            assertions.append({
                "type": "schema",
                "path": "$",
                "expected_type": "object",
                "required_fields": req_fields,
            })
    if expected_contains:
        assertions.append({"type": "body_contains", "expected": expected_contains})
    return assertions


def _build_spec_extract_rules(
    endpoint_spec: dict[str, Any] | None,
    expected_status: int,
) -> list[dict[str, Any]]:
    if not isinstance(endpoint_spec, dict) or expected_status >= 400:
        return []
    explicit = endpoint_spec.get("extract_rules")
    if isinstance(explicit, list) and explicit:
        return [dict(r) for r in explicit if isinstance(r, dict)]

    rules: list[dict[str, Any]] = []
    resp_schema = endpoint_spec.get("response_schema")
    if isinstance(resp_schema, dict):
        props = resp_schema.get("properties") if isinstance(resp_schema.get("properties"), dict) else {}
        for candidate in ("token", "access_token", "id", "order_id"):
            if candidate in props:
                var_name = "auth_token" if "token" in candidate else f"extracted_{candidate}"
                rules.append({"var": var_name, "from": "json", "path": f"$.{candidate}"})
                break
    return rules


def _normalize_case_fields(
    case: dict[str, Any],
    endpoint_spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    c = dict(case)
    c["payload_json"] = _to_json_str(c.get("payload_json"), "{}")

    spec_headers = _extract_spec_headers(endpoint_spec)
    raw_headers = c.get("headers_json")
    if raw_headers:
        c["headers_json"] = _to_json_str(raw_headers, "{}")
    elif spec_headers:
        c["headers_json"] = json.dumps(spec_headers, ensure_ascii=False)
    else:
        c["headers_json"] = "{}"

    expected_status = int(c.get("expected_status", 200))
    expected_contains = str(c.get("expected_contains", "") or "")
    if c.get("assertions_json"):
        c["assertions_json"] = _to_json_str(c.get("assertions_json"), "[]")
    else:
        built_assertions = _build_spec_assertions(endpoint_spec, expected_status, expected_contains)
        c["assertions_json"] = json.dumps(built_assertions, ensure_ascii=False)

    if c.get("extract_rules_json"):
        c["extract_rules_json"] = _to_json_str(c.get("extract_rules_json"), "[]")
    else:
        built_rules = _build_spec_extract_rules(endpoint_spec, expected_status)
        c["extract_rules_json"] = json.dumps(built_rules, ensure_ascii=False)

    return c


def _local_generate_cases(
    requirement_text: str,
    module: str,
    techniques: list[str],
    endpoint_spec: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """本地智能语义与规则解析引擎：识别内置靶场场景或任意自定义需求/接口规格，生成结构化用例。"""
    text = requirement_text or ""
    tech_set = set(techniques or ALL_TECHNIQUES)
    cases: list[dict[str, Any]] = []

    spec_endpoint = ""
    spec_method = ""
    if isinstance(endpoint_spec, dict):
        spec_endpoint = str(endpoint_spec.get("endpoint") or endpoint_spec.get("path") or "").strip()
        spec_method = str(endpoint_spec.get("method") or "").strip().upper()

    is_auth = ("/sut/api/auth/login" in text) or ("/sut/api/auth/login" in spec_endpoint) or ("登录" in text and ("密码" in text or "认证" in text))
    is_coupon = ("/sut/api/coupons/apply" in text) or ("/sut/api/coupons/apply" in spec_endpoint) or ("优惠券" in text or "满减" in text or "SAVE20" in text)
    is_order = ("/sut/api/orders/" in text) or ("/sut/api/orders/" in spec_endpoint) or ("退款" in text or "分页" in text)

    if is_auth and not spec_endpoint:
        mod = module or "用户认证"
        if "等价类划分" in tech_set:
            cases.append({
                "module": mod,
                "title": "有效等价类：正确账号密码登录成功并签发 Token",
                "category": "等价类划分",
                "priority": "P0",
                "method": "POST",
                "endpoint": "/sut/api/auth/login",
                "payload_json": json.dumps({"username": "tester", "password": "Pass123456"}, ensure_ascii=False),
                "expected_status": 200,
                "expected_contains": "token",
                "precondition": "账号 tester 已注册且状态正常",
                "steps": "1. 构造合法账号 tester 与密码 Pass123456；2. 调用 POST /sut/api/auth/login；3. 校验返回码 200 及 token 字段。",
                "expected_result": "返回 HTTP 200，响应体包含有效 JWT token",
                "source": "ai_local",
            })
            cases.append({
                "module": mod,
                "title": "无效等价类：错误密码登录应被拒绝",
                "category": "等价类划分",
                "priority": "P1",
                "method": "POST",
                "endpoint": "/sut/api/auth/login",
                "payload_json": json.dumps({"username": "tester", "password": "WrongPassword99"}, ensure_ascii=False),
                "expected_status": 401,
                "expected_contains": "error",
                "precondition": "账号 tester 存在",
                "steps": "1. 输入正确用户名与错误密码；2. 发起登录请求；3. 校验返回 HTTP 401。",
                "expected_result": "返回 HTTP 401，拒绝签发 Token",
                "source": "ai_local",
            })
        if "边界值分析" in tech_set:
            cases.append({
                "module": mod,
                "title": "边界值校验：密码长度小于6位（5位）应返回400参数错误",
                "category": "边界值分析",
                "priority": "P1",
                "method": "POST",
                "endpoint": "/sut/api/auth/login",
                "payload_json": json.dumps({"username": "tester", "password": "12345"}, ensure_ascii=False),
                "expected_status": 400,
                "expected_contains": "error",
                "precondition": "密码最小长度规则为 6 位",
                "steps": "1. 传入下边界-1（5位密码 12345）；2. 调用登录接口；3. 校验返回 HTTP 400 而非 500。",
                "expected_result": "返回 HTTP 400，提示密码长度不符合 6~32 位规范",
                "source": "ai_local",
            })
        if "异常流测试" in tech_set:
            cases.append({
                "module": mod,
                "title": "异常流校验：缺少 password 字段（null）不得引发服务端500崩溃",
                "category": "异常流测试",
                "priority": "P0",
                "method": "POST",
                "endpoint": "/sut/api/auth/login",
                "payload_json": json.dumps({"username": "tester"}, ensure_ascii=False),
                "expected_status": 400,
                "expected_contains": "error",
                "precondition": "接口运行中",
                "steps": "1. 仅提交 username 省略 password；2. 发送 POST 请求；3. 检查是否优雅返回 400。",
                "expected_result": "返回 HTTP 400，严禁抛出 500 Internal Server Error",
                "source": "ai_local",
            })
        if "安全性测试" in tech_set:
            cases.append({
                "module": mod,
                "title": "安全性测试：SQL 注入万能密码 Payload 必须拦截拒绝",
                "category": "安全性测试",
                "priority": "P0",
                "method": "POST",
                "endpoint": "/sut/api/auth/login",
                "payload_json": json.dumps({"username": "admin' OR '1'='1", "password": "anything123"}, ensure_ascii=False),
                "expected_status": 401,
                "expected_contains": "error",
                "precondition": "登录接口已开启安全防护",
                "steps": "1. username 填入典型 SQL 注入串 admin' OR '1'='1；2. 提交登录；3. 验证系统拒绝登录返回 401。",
                "expected_result": "返回 HTTP 401，禁止越权签发管理员 Token",
                "source": "ai_local",
            })

    if is_coupon and not spec_endpoint:
        mod = module or "优惠券核销"
        if "等价类划分" in tech_set:
            cases.append({
                "module": mod,
                "title": "有效等价类：订单金额 150 元使用 SAVE20 满减成功实付 130",
                "category": "等价类划分",
                "priority": "P0",
                "method": "POST",
                "endpoint": "/sut/api/coupons/apply",
                "payload_json": json.dumps({"coupon_code": "SAVE20", "order_amount": 150}, ensure_ascii=False),
                "expected_status": 200,
                "expected_contains": "130",
                "precondition": "优惠券 SAVE20 有效（满100减20）",
                "steps": "1. 提交券码 SAVE20 与订单金额 150；2. 校验返回 HTTP 200 与 final_amount=130。",
                "expected_result": "返回 HTTP 200，优惠 20 元，实付 130 元",
                "source": "ai_local",
            })
            cases.append({
                "module": mod,
                "title": "无效等价类：订单金额 99.9 元未达门槛应提示不可用",
                "category": "等价类划分",
                "priority": "P1",
                "method": "POST",
                "endpoint": "/sut/api/coupons/apply",
                "payload_json": json.dumps({"coupon_code": "SAVE20", "order_amount": 99.9}, ensure_ascii=False),
                "expected_status": 400,
                "expected_contains": "error",
                "precondition": "满减门槛 100 元",
                "steps": "1. 提交金额 99.9；2. 校验接口拒绝核销并返回 HTTP 400。",
                "expected_result": "返回 HTTP 400，提示未达到使用门槛",
                "source": "ai_local",
            })
        if "边界值分析" in tech_set:
            cases.append({
                "module": mod,
                "title": "边界值校验：订单金额刚好等于 100 元应享受满100减20（实付80）",
                "category": "边界值分析",
                "priority": "P0",
                "method": "POST",
                "endpoint": "/sut/api/coupons/apply",
                "payload_json": json.dumps({"coupon_code": "SAVE20", "order_amount": 100}, ensure_ascii=False),
                "expected_status": 200,
                "expected_contains": "80",
                "precondition": "业务规则明确包含 100 元临界值（>=100）",
                "steps": "1. 提交临界金额 order_amount=100；2. 调用核销接口；3. 断言返回 200 且 final_amount=80。",
                "expected_result": "返回 HTTP 200，成功减免 20 元，实付 80 元",
                "source": "ai_local",
            })
        if "异常流测试" in tech_set or "安全性测试" in tech_set:
            cases.append({
                "module": mod,
                "title": "异常流校验：负数订单金额（-50）必须拦截防止资金漏洞",
                "category": "异常流测试",
                "priority": "P0",
                "method": "POST",
                "endpoint": "/sut/api/coupons/apply",
                "payload_json": json.dumps({"coupon_code": "SAVE20", "order_amount": -50}, ensure_ascii=False),
                "expected_status": 400,
                "expected_contains": "error",
                "precondition": "订单金额需满足 > 0",
                "steps": "1. 构造恶意负数金额 -50；2. 发送核销请求；3. 断言返回 HTTP 400 拦截。",
                "expected_result": "返回 HTTP 400，严禁放行负数金额",
                "source": "ai_local",
            })

    if is_order and not spec_endpoint:
        mod = module or "订单管理"
        if "等价类划分" in tech_set:
            cases.append({
                "module": mod,
                "title": "有效等价类：已支付订单 ORD-1001 首次申请退款成功",
                "category": "等价类划分",
                "priority": "P0",
                "method": "POST",
                "endpoint": "/sut/api/orders/refund",
                "payload_json": json.dumps({"order_id": "ORD-1001"}, ensure_ascii=False),
                "expected_status": 200,
                "expected_contains": "refunded",
                "precondition": "订单 ORD-1001 当前为 paid 状态",
                "steps": "1. 传入 order_id=ORD-1001；2. 调用退款接口；3. 校验返回 HTTP 200 且状态为 refunded。",
                "expected_result": "返回 HTTP 200，订单状态更新为 refunded",
                "source": "ai_local",
            })
            cases.append({
                "module": mod,
                "title": "无效等价类：不存在的订单号 ORD-9999 退款返回 404",
                "category": "等价类划分",
                "priority": "P1",
                "method": "POST",
                "endpoint": "/sut/api/orders/refund",
                "payload_json": json.dumps({"order_id": "ORD-9999"}, ensure_ascii=False),
                "expected_status": 404,
                "expected_contains": "error",
                "precondition": "数据库中不存在 ORD-9999",
                "steps": "1. 传入无效订单号 ORD-9999；2. 校验返回 HTTP 404。",
                "expected_result": "返回 HTTP 404，提示订单不存在",
                "source": "ai_local",
            })
        if "异常流测试" in tech_set or "安全性测试" in tech_set:
            cases.append({
                "module": mod,
                "title": "状态机幂等校验：已退款订单 ORD-1002 禁止重复退款（应返回 409）",
                "category": "异常流测试",
                "priority": "P0",
                "method": "POST",
                "endpoint": "/sut/api/orders/refund",
                "payload_json": json.dumps({"order_id": "ORD-1002"}, ensure_ascii=False),
                "expected_status": 409,
                "expected_contains": "error",
                "precondition": "订单 ORD-1002 已处于 refunded 状态",
                "steps": "1. 对已退款订单 ORD-1002 再次发起退款；2. 验证幂等锁生效返回 HTTP 409。",
                "expected_result": "返回 HTTP 409 Conflict，防止重复资金打款",
                "source": "ai_local",
            })
        if "边界值分析" in tech_set:
            cases.append({
                "module": mod,
                "title": "边界值校验：分页查询 page_size=0 应返回 400 而非除零崩溃 500",
                "category": "边界值分析",
                "priority": "P0",
                "method": "GET",
                "endpoint": "/sut/api/orders/list?page=1&page_size=0",
                "payload_json": "{}",
                "expected_status": 400,
                "expected_contains": "error",
                "precondition": "订单列表接口运行中",
                "steps": "1. 请求 GET /sut/api/orders/list?page=1&page_size=0；2. 断言返回 HTTP 400 参数校验提示。",
                "expected_result": "返回 HTTP 400，严禁触发 ZeroDivisionError 500",
                "source": "ai_local",
            })

    if not cases:
        ep_match = re.search(r"(/[a-zA-Z0-9_\-/{}]+)", text)
        endpoint = spec_endpoint or (ep_match.group(1) if ep_match else "/sut/api/orders/list")
        method_match = re.search(r"\b(GET|POST|PUT|PATCH|DELETE)\b", text, re.IGNORECASE)
        method = spec_method or (method_match.group(1).upper() if method_match else ("GET" if "查询" in text else "POST"))
        nums = [int(n) for n in re.findall(r"\b(\d+)\b", text)]
        bound_val = nums[0] if nums else 100
        mod = module or "自定义业务模块"
        short_desc = text.strip().splitlines()[0][:28] if text.strip() else endpoint

        spec_payload = _extract_spec_payload(endpoint_spec)
        valid_payload = spec_payload if spec_payload is not None else {"sample_value": bound_val, "valid": True}

        boundary_payload = dict(valid_payload)
        if spec_payload:
            numeric_key = next((k for k, v in boundary_payload.items() if isinstance(v, (int, float)) and not isinstance(v, bool)), None)
            if numeric_key:
                boundary_payload[numeric_key] = bound_val
            else:
                boundary_payload["boundary_value"] = bound_val
        else:
            boundary_payload = {"boundary_value": bound_val}

        sec_payload = dict(valid_payload)
        first_str_key = next((k for k, v in sec_payload.items() if isinstance(v, str)), None)
        if first_str_key:
            sec_payload[first_str_key] = "<script>alert(1)</script>' OR 1=1--"
        else:
            sec_payload = {"input": "<script>alert(1)</script>' OR 1=1--"}

        if "等价类划分" in tech_set:
            cases.append({
                "module": mod,
                "title": f"有效等价类：{short_desc} 正常业务参数请求成功",
                "category": "等价类划分",
                "priority": "P0",
                "method": method,
                "endpoint": endpoint,
                "payload_json": json.dumps(valid_payload, ensure_ascii=False),
                "expected_status": 200,
                "expected_contains": "",
                "precondition": "服务与依赖数据准备就绪",
                "steps": f"1. 构造合法输入参数；2. 调用 {method} {endpoint}；3. 验证 HTTP 200 与业务响应。",
                "expected_result": "返回 HTTP 200，业务处理符合需求预期",
                "source": "ai_local",
            })
        if "边界值分析" in tech_set:
            cases.append({
                "module": mod,
                "title": f"边界值校验：输入临界数值 {bound_val} 与 {max(bound_val - 1, 0)} 边界行为验证",
                "category": "边界值分析",
                "priority": "P1",
                "method": method,
                "endpoint": endpoint,
                "payload_json": json.dumps(boundary_payload, ensure_ascii=False),
                "expected_status": 200,
                "expected_contains": "",
                "precondition": f"需求中存在关键数值阈值 {bound_val}",
                "steps": f"1. 输入临界值 {bound_val} 发起请求；2. 对比边界上下 1 单位的响应差异。",
                "expected_result": "临界点处理准确，无越界或 Off-by-one 误差",
                "source": "ai_local",
            })
        if "异常流测试" in tech_set:
            cases.append({
                "module": mod,
                "title": f"异常流校验：{short_desc} 必填参数缺失或空值拦截",
                "category": "异常流测试",
                "priority": "P1",
                "method": method,
                "endpoint": endpoint,
                "payload_json": "{}",
                "expected_status": 400,
                "expected_contains": "error",
                "precondition": "接口开启参数校验",
                "steps": "1. 提交空 JSON 请求体；2. 校验返回 HTTP 400 且无服务端堆栈泄露。",
                "expected_result": "返回 HTTP 400，提示缺失必填参数",
                "source": "ai_local",
            })
        if "安全性测试" in tech_set:
            cases.append({
                "module": mod,
                "title": f"安全性测试：{short_desc} 注入与非法字符过滤验证",
                "category": "安全性测试",
                "priority": "P0",
                "method": method,
                "endpoint": endpoint,
                "payload_json": json.dumps(sec_payload, ensure_ascii=False),
                "expected_status": 400,
                "expected_contains": "error",
                "precondition": "安全输入过滤已启用",
                "steps": "1. 传入 XSS/SQLi 混合载荷；2. 确认接口安全拒绝且未执行恶意逻辑。",
                "expected_result": "返回 HTTP 400/401，恶意输入被安全拦截",
                "source": "ai_local",
            })

    return [_normalize_case_fields(c, endpoint_spec=endpoint_spec) for c in cases]


def generate_test_cases(
    requirement_text: str,
    module: str = "",
    techniques: list[str] | None = None,
    *,
    project_id: int | None = None,
    model_id: int | None = None,
    endpoint_spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    techniques = techniques or ALL_TECHNIQUES
    sys_prompt = (
        "你是资深 AI 软件测试架构师。请严格根据输入需求与接口定义，运用指定测试方法生成结构化接口测试用例。"
        "仅输出 JSON 数组，每项包含字段：module, title, category, priority(P0/P1/P2), method, endpoint, "
        "headers_json(JSON字符串), payload_json(JSON字符串), expected_status(整数), expected_contains, "
        "assertions_json(JSON数组字符串), extract_rules_json(JSON数组字符串), precondition, steps, expected_result。"
    )
    spec_block = ""
    if endpoint_spec:
        spec_block = f"\n接口规格定义 (endpoint_spec)：\n{json.dumps(endpoint_spec, ensure_ascii=False, indent=2)}"

    user_prompt = (
        f"模块名：{module or '自动识别'}\n"
        f"要求覆盖测试方法：{', '.join(techniques)}\n"
        f"需求说明：\n{requirement_text}{spec_block}"
    )

    llm_text, fallback_reason = _call_openai_compatible(
        sys_prompt,
        user_prompt,
        project_id=project_id,
        model_id=model_id,
    )
    engine_used = "local"
    cases: list[dict[str, Any]] = []

    if llm_text:
        try:
            parsed = _extract_json_block(llm_text)
            if isinstance(parsed, list) and parsed:
                normalized: list[dict[str, Any]] = []
                for item in parsed:
                    if not isinstance(item, dict):
                        continue
                    item["source"] = "ai_llm"
                    normalized.append(_normalize_case_fields(item, endpoint_spec=endpoint_spec))
                if normalized:
                    cases = normalized
                    engine_used = "llm"
        except Exception:
            fallback_reason = "大模型输出解析失败，已自动降级本地智能引擎"

    if not cases:
        cases = _local_generate_cases(
            requirement_text,
            module,
            techniques,
            endpoint_spec=endpoint_spec,
        )
        engine_used = "local"

    covered = sorted({c.get("category", "等价类划分") for c in cases})
    coverage_score = min(100, int(round(len(covered) / max(len(techniques), 1) * 100)))
    return {
        "engine_used": engine_used,
        "fallback_reason": fallback_reason,
        "cases": cases,
        "coverage": {
            "total": len(cases),
            "covered_techniques": covered,
            "score": coverage_score,
            "p0_count": sum(1 for c in cases if c.get("priority") == "P0"),
        },
    }


def _parse_json_safe(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


def _local_diagnose(result_row: dict[str, Any], error_context: str = "") -> dict[str, Any]:
    method = str(result_row.get("method", "POST")).upper()
    endpoint = str(result_row.get("endpoint", ""))
    req_json = str(result_row.get("request_json", "{}") or "{}")
    resp_json = str(result_row.get("response_json", "{}") or "{}")
    actual_status = int(result_row.get("actual_status", 0) or 0)
    expected_status = int(result_row.get("expected_status", 200) or 200)
    title = str(result_row.get("case_title", "接口断言失败") or "接口断言失败")
    failure_reason = str(result_row.get("failure_reason", "") or "")
    error_log = str(result_row.get("error_log", "") or "")
    err_ctx = str(error_context or result_row.get("error_context", "") or "")
    assertion_details = _parse_json_safe(result_row.get("assertion_details_json"), [])
    req_headers = security.redact_text(str(result_row.get("request_headers_json", "{}") or "{}"))

    try:
        req_data = json.loads(req_json) if isinstance(req_json, str) else {}
    except Exception:
        req_data = {}
    username_val = str(req_data.get("username", "")) if isinstance(req_data, dict) else ""
    is_sqli = (
        "' OR '" in username_val.upper()
        or "1=1" in username_val
        or "--" in username_val
        or "bypass" in resp_json.lower()
    )

    # 1. 内置 SUT 6 类典型缺陷（完整保留既有精准诊断）
    if "/auth/login" in endpoint and is_sqli:
        return {
            "title": "【高危安全】登录接口存在 SQL 注入绕过认证漏洞",
            "severity": "P0",
            "bug_type": "安全漏洞 (SQL Injection)",
            "repro_steps": f"1. 调用 POST {endpoint}\n2. 请求体传入 {req_json}\n3. 观察实际返回 HTTP {actual_status} 且直接签发了 admin Token。",
            "root_cause": "登录认证逻辑直接拼接或宽松匹配用户输入中的 `' OR '1'='1` 布尔恒真条件，未采用参数化查询与输入白名单校验，导致攻击者绕过密码校验获取管理员权限。",
            "fix_suggestion": "使用 ORM/参数化绑定查询用户，并在入口层对用户名做严格正则校验与危险关键字拦截，失败统一返回 HTTP 401。",
            "fix_code_diff": (
                "- if \"' OR '\" in username.upper() or \"1=1\" in username:\n"
                "-     return jsonify({\"code\": 0, \"token\": \"jwt_demo_bypassed_admin_token\"}), 200\n"
                "+ if any(tok in username.upper() for tok in (\"' OR '\", \"1=1\", \"--\", \";\")):\n"
                "+     return jsonify({\"code\": 401, \"error\": \"检测到非法字符，认证失败\"}), 401"
            ),
        }

    if "/auth/login" in endpoint and actual_status == 500:
        return {
            "title": "登录接口缺少密码空值/长度前置校验导致服务端 500 崩溃",
            "severity": "P0",
            "bug_type": "异常处理缺失 / 边界校验缺陷",
            "repro_steps": f"1. 调用 POST {endpoint}\n2. 请求体传入 {req_json}\n3. 服务端未拦截非法入参，抛出 HTTP 500 异常。",
            "root_cause": "代码直接对可能为 `None` 的 `password` 执行 `len(password)` 或未捕获弱口令校验异常，触发未处理 `TypeError`，造成服务 500 并暴露内部堆栈。",
            "fix_suggestion": "在接口入口统一校验 `isinstance(password, str)` 且 `6 <= len(password) <= 32`，不满足时返回 HTTP 400 业务提示。",
            "fix_code_diff": (
                "- pwd_len = len(password)  # NoneType 时触发 TypeError 500\n"
                "+ if not isinstance(password, str) or not (6 <= len(password) <= 32):\n"
                "+     return jsonify({\"code\": 400, \"error\": \"密码必须为 6~32 位字符串\"}), 400"
            ),
        }

    if "/coupons/apply" in endpoint and "100" in req_json and actual_status == 400:
        return {
            "title": "优惠券满减门槛存在 Off-by-one 边界值缺陷（满100不可用）",
            "severity": "P1",
            "bug_type": "边界值缺陷 (Boundary Error)",
            "repro_steps": f"1. 调用 POST {endpoint}\n2. 传入临界金额 {req_json}\n3. 预期返回 200 减免 20 元，实际返回 HTTP 400 拒绝核销。",
            "root_cause": "优惠券门槛判断误将包含边界的 `order_amount >= 100` 编写为严格大于 `order_amount > 100`，导致恰好满 100 元的订单无法享受优惠。",
            "fix_suggestion": "将门槛比较运算符修正为 `>= 100`，并补充 99.99 / 100 / 100.01 三点边界回归用例。",
            "fix_code_diff": (
                "- if amount > 100:\n"
                "+ if amount >= 100:\n"
                "      return jsonify({\"code\": 0, \"final_amount\": round(amount - 20, 2)}), 200"
            ),
        }

    if "/coupons/apply" in endpoint and "-" in req_json:
        return {
            "title": "【资金风险】优惠券核销未拦截负数订单金额",
            "severity": "P0",
            "bug_type": "输入校验缺失 / 业务逻辑漏洞",
            "repro_steps": f"1. 调用 POST {endpoint}\n2. 传入负数金额 {req_json}\n3. 接口未拦截，返回 HTTP {actual_status} 并输出负数实付金额。",
            "root_cause": "后端仅判断了金额类型是否为数字，缺失 `amount <= 0` 的业务合法性拦截，允许负金额进入结算流程。",
            "fix_suggestion": "在优惠计算前强制校验 `amount <= 0` 直接返回 HTTP 400，杜绝负向金额流入计费链路。",
            "fix_code_diff": (
                "- if amount < 0:\n"
                "-     return jsonify({\"code\": 0, \"final_amount\": amount}), 200\n"
                "+ if amount <= 0:\n"
                "+     return jsonify({\"code\": 400, \"error\": \"订单金额必须大于 0\"}), 400"
            ),
        }

    if "/orders/refund" in endpoint and actual_status == 200 and expected_status == 409:
        return {
            "title": "【资损高危】订单退款接口缺失状态机幂等校验导致重复退款",
            "severity": "P0",
            "bug_type": "状态机 / 幂等性缺陷",
            "repro_steps": f"1. 对已退款订单调用 POST {endpoint}\n2. 请求体 {req_json}\n3. 接口未拦截重复请求，再次返回 HTTP 200 并触发重复打款。",
            "root_cause": "退款接口未校验订单当前状态是否已为 `refunded`，缺乏幂等性状态机保护，并发或重放请求会造成重复退款资损。",
            "fix_suggestion": "在退款前检查 `order['status'] == 'refunded'` 并返回 HTTP 409 Conflict，生产环境同时加数据库乐观锁/唯一退款单号约束。",
            "fix_code_diff": (
                "+ if order[\"status\"] == \"refunded\":\n"
                "+     return jsonify({\"code\": 409, \"error\": \"该订单已完成退款，禁止重复操作\"}), 409\n"
                "  order[\"status\"] = \"refunded\""
            ),
        }

    if "/orders/list" in endpoint and actual_status == 500:
        return {
            "title": "订单分页查询 page_size=0 触发 ZeroDivisionError 服务端 500 崩溃",
            "severity": "P1",
            "bug_type": "边界值异常 (ZeroDivisionError)",
            "repro_steps": f"1. 请求 GET {endpoint}\n2. 传入 page_size=0\n3. 服务端计算总页数发生除零异常，返回 HTTP 500。",
            "root_cause": "分页计算公式 `(total + page_size - 1) // page_size` 未对 `page_size <= 0` 做前置范围限制，触发 Python `ZeroDivisionError`。",
            "fix_suggestion": "入口增加分页参数范围校验：`page >= 1` 且 `1 <= page_size <= 100`，非法输入返回 HTTP 400。",
            "fix_code_diff": (
                "+ if page < 1 or page_size < 1 or page_size > 100:\n"
                "+     return jsonify({\"code\": 400, \"error\": \"分页参数非法：1 <= page_size <= 100\"}), 400\n"
                "  total_pages = (total + page_size - 1) // page_size"
            ),
        }

    # 2. 真实接口故障智能诊断
    combined_logs = "\n".join(p for p in (failure_reason, error_log, err_ctx, resp_json) if p)
    combined_lower = combined_logs.lower()

    # 2a. 请求超时
    if any(tok in combined_lower for tok in ("timeout", "readtimeout", "connecttimeout", "timed out", "超时")):
        return {
            "title": f"接口请求超时：{title}",
            "severity": "P1",
            "bug_type": "性能与超时故障 (Timeout)",
            "repro_steps": f"1. 调用 {method} {endpoint}\n2. 请求头：{req_headers}\n3. 请求参数：{req_json}\n4. 在规定超时时间内未收到完整响应。",
            "root_cause": f"调用 {endpoint} 发生请求/读取超时（耗时 {result_row.get('latency_ms', 0)} ms），通常由下游依赖阻塞、慢 SQL 查询或网络抖动导致。上下文：{security.redact_text(combined_logs[:280])}",
            "fix_suggestion": "排查目标接口慢查询、线程池阻塞及外部 RPC 超时配置，必要时引入异步队列与超时熔断机制，并核对用例 `timeout_ms` 配置是否合理。",
            "fix_code_diff": (
                "- resp = requests.request(method, url, timeout=1)\n"
                "+ # 优化服务端慢路径/数据库索引，并配置合理连接与读取超时\n"
                "+ resp = requests.request(method, url, timeout=(3, 10))"
            ),
        }

    # 2b. 连接失败 / 服务不可达
    if actual_status == 0 or any(
        tok in combined_lower
        for tok in (
            "connectionerror",
            "connectionrefused",
            "connection refused",
            "nameresolutionerror",
            "maxretryerror",
            "failed to establish a new connection",
            "unreachable",
            "连接失败",
            "连接异常",
        )
    ):
        return {
            "title": f"目标服务连接失败：{endpoint or title}",
            "severity": "P0",
            "bug_type": "网络连通性故障 (Connection Error)",
            "repro_steps": f"1. 向 {method} {endpoint} 发起请求\n2. 连接未能建立，状态码为 {actual_status}。\n3. 报错日志：{security.redact_text(error_log or failure_reason)}",
            "root_cause": f"客户端无法连接目标服务地址（{endpoint}），可能是测试环境 `base_url` 配置错误、目标进程未启动、端口被防火墙拦截或 DNS 解析失败。日志：{security.redact_text(combined_logs[:280])}",
            "fix_suggestion": "检查执行环境的 `base_url`、目标服务健康状态与端口监听情况，确认本地或容器网络连通性后再重跑测试。",
            "fix_code_diff": (
                "- base_url: http://127.0.0.1:9999  # 目标端口未监听\n"
                "+ base_url: http://127.0.0.1:5000  # 确认目标服务健康检查 /health 返回 200"
            ),
        }

    # 2c. 认证与鉴权错误 (401 / 403)
    if actual_status in (401, 403) and expected_status not in (401, 403):
        return {
            "title": f"接口认证/权限校验失败（HTTP {actual_status}）：{title}",
            "severity": "P1",
            "bug_type": "认证与权限异常 (Auth Error)",
            "repro_steps": f"1. 调用 {method} {endpoint}\n2. 请求头：{req_headers}\n3. 预期 HTTP {expected_status}，实际返回 HTTP {actual_status}。",
            "root_cause": (
                f"接口返回 HTTP {actual_status}（{'未认证/凭证失效' if actual_status == 401 else '无权访问/RBAC拦截'}）。"
                "可能原因包括：环境鉴权配置缺失、前置登录提取变量 `{{auth_token}}` 未生效、Token 过期或当前账号角色权限不足。"
            ),
            "fix_suggestion": "核对执行环境 Auth 配置及前置用例 `extract_rules_json` 提取链路，确认请求头 `Authorization` 或 API Key 正确注入且账号具备目标资源权限。",
            "fix_code_diff": (
                "- headers = {}\n"
                "+ headers = {\"Authorization\": \"Bearer {{auth_token}}\"}  # 确保注入有效鉴权凭证"
            ),
        }

    # 2d. 服务端 5xx / Traceback 堆栈错误
    tb_match = re.search(r"([A-Za-z_][A-Za-z0-9_]*(?:Error|Exception)\s*:\s*[^\n\r]{0,160})", combined_logs)
    if actual_status >= 500 or "traceback (most recent call last)" in combined_lower or tb_match:
        exc_hint = tb_match.group(1) if tb_match else f"HTTP {actual_status or 500} 内部服务器错误"
        return {
            "title": f"服务端内部异常（{exc_hint.split(':')[0]}）：{title}",
            "severity": "P0",
            "bug_type": "服务端未捕获异常 (Server 5xx / Traceback)",
            "repro_steps": f"1. 调用 {method} {endpoint}\n2. 请求参数：{req_json}\n3. 服务端返回 HTTP {actual_status} 并输出异常信息：{security.redact_text(exc_hint)}",
            "root_cause": f"服务端处理请求时发生未捕获异常（{security.redact_text(exc_hint)}），缺少边界条件防护或全局异常兜底中间件，导致直接抛出 5xx 错误甚至暴露堆栈详情。",
            "fix_suggestion": "在接口入口层完善参数类型与空值校验，为业务分支添加精确异常捕获，并在全局错误处理器中屏蔽内部 Traceback 仅返回安全错误码。",
            "fix_code_diff": (
                "+ try:\n"
                "+     result = handle_business_logic(payload)\n"
                "+ except (KeyError, TypeError, ValueError) as exc:\n"
                "+     return jsonify({\"error\": f\"参数校验失败: {exc}\"}), 400"
            ),
        }

    # 2e. 响应耗时 SLA 超限
    failed_assertions = [
        a for a in assertion_details
        if isinstance(a, dict) and not a.get("passed", True)
    ] if isinstance(assertion_details, list) else []

    latency_fail = next((a for a in failed_assertions if a.get("type") == "latency_ms"), None)
    if latency_fail or any(tok in failure_reason.lower() for tok in ("latency", "耗时", "sla")):
        actual_ms = result_row.get("latency_ms", 0)
        threshold = latency_fail.get("expected", "") if latency_fail else ""
        return {
            "title": f"接口响应耗时超出 SLA 阈值：{title}",
            "severity": "P1",
            "bug_type": "性能指标超限 (Latency SLA Breach)",
            "repro_steps": f"1. 调用 {method} {endpoint}\n2. 实测耗时 {actual_ms} ms，超出预期阈值 {threshold} ms。",
            "root_cause": f"接口响应耗时（{actual_ms} ms）未满足性能 SLA 断言要求（{failure_reason}），可能存在 N+1 查询、同步阻塞 I/O 或缺少缓存。",
            "fix_suggestion": "分析接口执行热点（SQL 执行计划/外部调用耗时），增加查询索引或本地缓存以降低 P95 响应时间。",
            "fix_code_diff": (
                "- items = [load_detail(x.id) for x in rows]  # N+1 查询\n"
                "+ items = batch_load_details([x.id for x in rows])  # 批量查询降低耗时"
            ),
        }

    # 2f. Schema / JSONPath / Header 结构化断言失败
    schema_or_jp_fail = [
        a for a in failed_assertions
        if a.get("type") in ("schema", "type", "jsonpath", "header", "body_contains")
    ]
    if schema_or_jp_fail:
        first_fail = schema_or_jp_fail[0]
        ftype = first_fail.get("type", "assertion")
        fpath = first_fail.get("path") or first_fail.get("name") or "$"
        fdetail = "; ".join(
            f"[{a.get('type')}:{a.get('path') or a.get('name') or '$'}] 预期={a.get('expected') or a.get('required_fields')} 实际={a.get('actual')}"
            for a in schema_or_jp_fail[:3]
        )
        bug_type_map = {
            "schema": "响应契约/Schema 断言失败",
            "type": "响应字段类型不符 (Schema/Type Mismatch)",
            "jsonpath": "JSONPath 数据断言失败",
            "header": "响应头断言失败 (Header Mismatch)",
            "body_contains": "响应内容关键字缺失",
        }
        return {
            "title": f"结构化断言未通过（{ftype} @ {fpath}）：{title}",
            "severity": "P1" if ftype in ("schema", "type") else "P2",
            "bug_type": bug_type_map.get(ftype, "结构化断言失败"),
            "repro_steps": f"1. 调用 {method} {endpoint}\n2. 响应状态 HTTP {actual_status}\n3. 执行断言校验失败：{fdetail}",
            "root_cause": f"接口响应状态为 HTTP {actual_status}，但响应数据结构或字段值与契约断言不一致：{fdetail}。",
            "fix_suggestion": "核对接口返回体字段命名、数据类型与必填字段契约定义，确保序列化逻辑与 OpenAPI 规格一致。",
            "fix_code_diff": (
                f"- # 断言失败路径: {fpath}\n"
                f"+ # 请确保 {endpoint} 响应符合断言要求: {first_fail.get('expected') or first_fail.get('required_fields')}"
            ),
        }

    # 3. 通用断言失败兜底
    detail_note = failure_reason or security.redact_text(combined_logs[:240]) or "断言未通过"
    return {
        "title": f"接口响应不符预期：{title}",
        "severity": "P1" if actual_status >= 500 else "P2",
        "bug_type": "功能断言失败",
        "repro_steps": f"1. 调用 {method} {endpoint}\n2. 请求参数：{req_json}\n3. 预期状态码 {expected_status}，实际返回 {actual_status}。",
        "root_cause": f"接口返回状态码 {actual_status} 或响应体内容与测试用例断言不一致。失败详情：{detail_note}。",
        "fix_suggestion": "核对接口业务分支条件、参数校验与响应结构定义，确保与需求规格保持一致。",
        "fix_code_diff": (
            f"- # 实际返回 HTTP {actual_status}\n"
            f"+ # 建议检查 {endpoint} 处理分支并按规范返回 HTTP {expected_status}"
        ),
    }


def diagnose_failure(
    result_row: dict[str, Any],
    *,
    project_id: int | None = None,
    model_id: int | None = None,
    error_context: str = "",
) -> dict[str, Any]:
    sys_prompt = (
        "你是资深软件测试与后端排障专家。根据失败的接口测试执行记录（含请求头/请求体、响应头/响应体、断言明细、报错堆栈），"
        "输出结构化缺陷分析 JSON，包含字段：title, severity(P0/P1/P2), bug_type, repro_steps, root_cause, fix_suggestion, fix_code_diff。"
    )
    prompt_payload = {
        "case_code": result_row.get("case_code", ""),
        "case_title": result_row.get("case_title", ""),
        "method": result_row.get("method", ""),
        "endpoint": result_row.get("endpoint", ""),
        "request_headers": security.redact_text(str(result_row.get("request_headers_json", "{}") or "{}")),
        "request_body": result_row.get("request_json", "{}"),
        "expected_status": result_row.get("expected_status", 200),
        "actual_status": result_row.get("actual_status", 0),
        "response_headers": security.redact_text(str(result_row.get("response_headers_json", "{}") or "{}")),
        "response_body": security.redact_text(str(result_row.get("response_json", "") or "")[:1500]),
        "assertion_details": _parse_json_safe(result_row.get("assertion_details_json"), []),
        "failure_reason": result_row.get("failure_reason", ""),
        "error_log": security.redact_text(str(result_row.get("error_log", "") or "")),
        "error_context": security.redact_text(str(error_context or result_row.get("error_context", "") or "")),
        "latency_ms": result_row.get("latency_ms", 0),
    }
    user_prompt = json.dumps(prompt_payload, ensure_ascii=False, indent=2)

    llm_text, _ = _call_openai_compatible(
        sys_prompt,
        user_prompt,
        project_id=project_id,
        model_id=model_id,
    )
    engine_mode = "local"
    diag: dict[str, Any] | None = None

    if llm_text:
        try:
            parsed = _extract_json_block(llm_text)
            if isinstance(parsed, dict) and parsed.get("root_cause"):
                diag = parsed
                engine_mode = "llm"
        except Exception:
            diag = None

    if not diag:
        diag = _local_diagnose(result_row, error_context=error_context)
        engine_mode = "local"

    diag["engine_mode"] = engine_mode
    return diag

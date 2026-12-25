# -*- coding: utf-8 -*-
"""接口文档导入解析器：支持 OpenAPI 3.0.x / Swagger 2.0 (JSON/YAML) 与 Postman Collection v2.0/v2.1。"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlencode

import yaml

SUPPORTED_FORMATS = ("auto", "openapi", "swagger", "postman")
_HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")


def _parse_raw_document(content: str, fmt: str) -> dict[str, Any]:
    text = (content or "").strip()
    if not text:
        raise ValueError("接口文档内容不能为空")

    doc: Any = None
    json_err: Exception | None = None
    try:
        doc = json.loads(text)
    except Exception as exc:
        json_err = exc

    if doc is None and fmt != "postman":
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError as yexc:
            raise ValueError(f"JSON/YAML 解析失败：{yexc}") from yexc

    if doc is None:
        raise ValueError(f"JSON 解析失败：{json_err}")

    if not isinstance(doc, dict):
        raise ValueError("接口文档格式错误：根节点必须为 JSON/YAML 对象")
    return doc


def _detect_format(doc: dict[str, Any], fmt: str) -> str:
    norm = (fmt or "auto").strip().lower()
    alias = {
        "openapi3": "openapi",
        "openapi_3": "openapi",
        "swagger2": "swagger",
        "swagger_2": "swagger",
        "postman_v2": "postman",
        "postman2": "postman",
    }
    norm = alias.get(norm, norm)
    if norm not in SUPPORTED_FORMATS:
        raise ValueError(f"不支持的文档格式：{fmt}")

    if norm == "auto":
        if "openapi" in doc:
            return "openapi"
        if "swagger" in doc:
            return "swagger"
        info = doc.get("info")
        schema_url = str(info.get("schema", "")) if isinstance(info, dict) else ""
        if "item" in doc and isinstance(doc.get("item"), list) and (
            isinstance(info, dict) or "getpostman.com" in schema_url
        ):
            return "postman"
        if "paths" in doc and isinstance(doc.get("paths"), dict):
            return "openapi"
        raise ValueError("无法识别的接口文档结构，请上传有效的 OpenAPI 3.0 / Swagger 2.0 或 Postman v2.0/v2.1 文档")

    if norm in ("openapi", "swagger"):
        if "paths" not in doc or not isinstance(doc.get("paths"), dict):
            raise ValueError(f"{norm.upper()} 文档缺少有效的 paths 定义")
        if norm == "openapi" and "swagger" in doc and "openapi" not in doc:
            return "swagger"
        return norm

    if "item" not in doc or not isinstance(doc.get("item"), list):
        raise ValueError("Postman Collection 文档缺少有效的 item 列表")
    return "postman"


def _resolve_ref(
    root: dict[str, Any],
    ref: str,
    visited_refs: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return {}
    if ref in visited_refs:
        return {}

    next_visited = visited_refs | {ref}
    cur: Any = root
    for part in ref[2:].split("/"):
        token = part.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict) and token in cur:
            cur = cur[token]
        elif isinstance(cur, list):
            try:
                cur = cur[int(token)]
            except (ValueError, IndexError):
                return {}
        else:
            return {}

    if not isinstance(cur, dict):
        return {}
    if "$ref" in cur and isinstance(cur["$ref"], str):
        resolved_target = _resolve_ref(root, cur["$ref"], next_visited)
        merged = dict(resolved_target)
        for k, v in cur.items():
            if k != "$ref":
                merged[k] = v
        return merged
    return cur


def _deref_obj(
    root: dict[str, Any],
    obj: Any,
    visited_refs: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], frozenset[str]]:
    if not isinstance(obj, dict):
        return {}, visited_refs
    ref = obj.get("$ref")
    if isinstance(ref, str):
        if ref in visited_refs:
            return {}, visited_refs
        resolved = _resolve_ref(root, ref, visited_refs)
        next_visited = visited_refs | {ref}
        if not resolved:
            return {}, next_visited
        merged = dict(resolved)
        for k, v in obj.items():
            if k != "$ref":
                merged[k] = v
        return merged, next_visited
    return obj, visited_refs


def _sample_from_schema(
    root: dict[str, Any],
    schema: Any,
    visited_refs: frozenset[str] = frozenset(),
    depth: int = 0,
) -> Any:
    if depth > 10 or not isinstance(schema, dict):
        return {}

    ref = schema.get("$ref")
    if isinstance(ref, str):
        if ref in visited_refs:
            return {}
        visited_refs = visited_refs | {ref}
        schema = _resolve_ref(root, ref, visited_refs)
        if not schema:
            return {}

    if "example" in schema:
        return schema["example"]
    if "default" in schema:
        return schema["default"]
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return schema["enum"][0]

    if isinstance(schema.get("allOf"), list) and schema["allOf"]:
        combined: dict[str, Any] = {}
        for sub in schema["allOf"]:
            val = _sample_from_schema(root, sub, visited_refs, depth + 1)
            if isinstance(val, dict):
                combined.update(val)
            elif not combined:
                return val
        return combined

    for comb_key in ("oneOf", "anyOf"):
        if isinstance(schema.get(comb_key), list) and schema[comb_key]:
            return _sample_from_schema(root, schema[comb_key][0], visited_refs, depth + 1)

    stype = schema.get("type")
    if isinstance(stype, list):
        stype = next((t for t in stype if t != "null"), stype[0] if stype else "string")

    if stype == "object" or "properties" in schema:
        props = schema.get("properties")
        if not isinstance(props, dict):
            return {}
        out: dict[str, Any] = {}
        for prop_name, prop_schema in props.items():
            out[str(prop_name)] = _sample_from_schema(
                root, prop_schema, visited_refs, depth + 1
            )
        return out

    if stype == "array":
        items = schema.get("items")
        if isinstance(items, dict):
            return [_sample_from_schema(root, items, visited_refs, depth + 1)]
        return []

    if stype == "integer":
        minimum = schema.get("minimum")
        return int(minimum) if isinstance(minimum, (int, float)) else 1

    if stype == "number":
        minimum = schema.get("minimum")
        return float(minimum) if isinstance(minimum, (int, float)) else 10.0

    if stype == "boolean":
        return True

    if stype == "string" or stype is None:
        fmt = str(schema.get("format", "")).lower()
        if fmt == "email":
            return "tester@example.com"
        if fmt == "uuid":
            return "00000000-0000-0000-0000-000000000000"
        if fmt == "date":
            return "2026-01-01"
        if fmt in ("date-time", "datetime"):
            return "2026-01-01T00:00:00Z"
        if fmt in ("uri", "url"):
            return "https://example.com"
        return "sample"

    return {}


def _extract_openapi_base_url(doc: dict[str, Any], spec_type: str) -> str:
    if spec_type == "openapi":
        servers = doc.get("servers")
        if isinstance(servers, list) and servers:
            first = servers[0]
            if isinstance(first, dict):
                url = str(first.get("url", "") or "").strip()
                variables = first.get("variables")
                if isinstance(variables, dict):
                    for k, v in variables.items():
                        if isinstance(v, dict) and "default" in v:
                            url = url.replace(f"{{{k}}}", str(v["default"]))
                return url.rstrip("/") if url != "/" else "/"
        return ""

    host = str(doc.get("host", "") or "").strip()
    base_path = str(doc.get("basePath", "") or "").strip()
    schemes = doc.get("schemes")
    scheme = "https"
    if isinstance(schemes, list) and schemes:
        scheme = str(schemes[0] or "https").strip()
    if host:
        bp = ("/" + base_path.lstrip("/")) if base_path and base_path != "/" else ""
        return f"{scheme}://{host}{bp}".rstrip("/")
    return base_path.rstrip("/") if base_path != "/" else "/"


def _pick_expected_status(responses: Any) -> tuple[int, dict[str, Any]]:
    if not isinstance(responses, dict) or not responses:
        return 200, {}

    numeric_codes: list[tuple[int, dict[str, Any]]] = []
    for k, v in responses.items():
        if str(k).isdigit():
            numeric_codes.append((int(str(k)), v if isinstance(v, dict) else {}))

    if not numeric_codes:
        return 200, {}

    two_xx = sorted((c, v) for c, v in numeric_codes if 200 <= c < 300)
    if two_xx:
        return two_xx[0]
    numeric_codes.sort(key=lambda item: item[0])
    return numeric_codes[0]


def _build_schema_assertion(
    root: dict[str, Any],
    resp_obj: dict[str, Any],
    spec_type: str,
) -> list[dict[str, Any]]:
    resolved_resp, visited = _deref_obj(root, resp_obj)
    schema: dict[str, Any] = {}
    if spec_type == "openapi":
        content = resolved_resp.get("content")
        if isinstance(content, dict):
            media = (
                content.get("application/json")
                or content.get("*/*")
                or next(iter(content.values()), None)
            )
            if isinstance(media, dict) and isinstance(media.get("schema"), dict):
                schema, visited = _deref_obj(root, media["schema"], visited)
    else:
        if isinstance(resolved_resp.get("schema"), dict):
            schema, visited = _deref_obj(root, resolved_resp["schema"], visited)

    if not schema:
        return []

    expected_type = schema.get("type")
    if isinstance(expected_type, list):
        expected_type = next((t for t in expected_type if t != "null"), None)
    if not expected_type and "properties" in schema:
        expected_type = "object"

    required_fields = [
        str(f) for f in (schema.get("required") or []) if isinstance(f, str)
    ]

    if expected_type in ("object", "array", "string", "number", "integer", "boolean") or required_fields:
        assertion: dict[str, Any] = {"type": "schema", "path": "$"}
        if expected_type:
            assertion["expected_type"] = expected_type
        if required_fields:
            assertion["required_fields"] = required_fields
        return [assertion]
    return []


def _merge_parameters(
    root: dict[str, Any],
    path_params: Any,
    op_params: Any,
) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for raw_list in (path_params or [], op_params or []):
        if not isinstance(raw_list, list):
            continue
        for p in raw_list:
            param, _ = _deref_obj(root, p)
            name = str(param.get("name", "")).strip()
            location = str(param.get("in", "")).strip().lower()
            if name and location:
                merged[(location, name)] = param
    return list(merged.values())


def _sample_param_value(root: dict[str, Any], param: dict[str, Any]) -> Any:
    if "example" in param:
        return param["example"]
    if "default" in param:
        return param["default"]
    schema = param.get("schema")
    if isinstance(schema, dict):
        return _sample_from_schema(root, schema)
    return _sample_from_schema(root, param)


def _parse_openapi_or_swagger(
    doc: dict[str, Any],
    spec_type: str,
    *,
    generate_negative_cases: bool = False,
) -> dict[str, Any]:
    info = doc.get("info") if isinstance(doc.get("info"), dict) else {}
    title = str(info.get("title", "") or "导入接口集").strip()
    base_url = _extract_openapi_base_url(doc, spec_type)
    doc_security = doc.get("security")
    paths = doc.get("paths") or {}

    cases: list[dict[str, Any]] = []
    source_tag = "spec_swagger" if spec_type == "swagger" else "spec_openapi"

    for raw_path, path_item_raw in paths.items():
        path_item, _ = _deref_obj(doc, path_item_raw)
        if not path_item:
            continue
        path_level_params = path_item.get("parameters")

        for method in _HTTP_METHODS:
            op_raw = path_item.get(method)
            if not isinstance(op_raw, dict):
                continue
            op = op_raw
            tags = op.get("tags")
            module = (
                str(tags[0]).strip()
                if isinstance(tags, list) and tags and str(tags[0]).strip()
                else "接口导入"
            )
            op_summary = str(op.get("summary") or op.get("operationId") or f"{method.upper()} {raw_path}").strip()

            params = _merge_parameters(doc, path_level_params, op.get("parameters"))
            endpoint_path = str(raw_path)
            query_params: dict[str, Any] = {}
            headers: dict[str, str] = {}
            body_payload: Any = {}
            body_schema: dict[str, Any] = {}
            has_body = False
            form_data: dict[str, Any] = {}

            for param in params:
                pname = str(param.get("name", "")).strip()
                pin = str(param.get("in", "")).strip().lower()
                if pin == "path":
                    val = _sample_param_value(doc, param)
                    endpoint_path = endpoint_path.replace(f"{{{pname}}}", str(val))
                elif pin == "query":
                    query_params[pname] = _sample_param_value(doc, param)
                elif pin == "header":
                    headers[pname] = str(_sample_param_value(doc, param))
                elif pin == "body" and isinstance(param.get("schema"), dict):
                    has_body = True
                    body_schema, visited = _deref_obj(doc, param["schema"])
                    body_payload = _sample_from_schema(doc, body_schema, visited)
                elif pin == "formdata":
                    has_body = True
                    form_data[pname] = _sample_param_value(doc, param)

            if spec_type == "openapi" and isinstance(op.get("requestBody"), dict):
                req_body, rb_visited = _deref_obj(doc, op["requestBody"])
                content_map = req_body.get("content")
                if isinstance(content_map, dict) and content_map:
                    media = (
                        content_map.get("application/json")
                        or content_map.get("application/x-www-form-urlencoded")
                        or content_map.get("*/*")
                        or next(iter(content_map.values()), None)
                    )
                    if isinstance(media, dict):
                        has_body = True
                        if "example" in media:
                            body_payload = media["example"]
                        elif isinstance(media.get("examples"), dict) and media["examples"]:
                            first_ex = next(iter(media["examples"].values()))
                            if isinstance(first_ex, dict) and "value" in first_ex:
                                body_payload = first_ex["value"]
                        if isinstance(media.get("schema"), dict):
                            body_schema, s_visited = _deref_obj(doc, media["schema"], rb_visited)
                            if body_payload == {}:
                                body_payload = _sample_from_schema(doc, body_schema, s_visited)
                        if (
                            "application/x-www-form-urlencoded" in content_map
                            and "application/json" not in content_map
                            and "Content-Type" not in headers
                        ):
                            headers["Content-Type"] = "application/x-www-form-urlencoded"

            if not has_body and form_data:
                has_body = True
                body_payload = form_data
                headers.setdefault("Content-Type", "application/x-www-form-urlencoded")

            if not endpoint_path.startswith("/"):
                endpoint_path = "/" + endpoint_path
            if query_params:
                sep = "&" if "?" in endpoint_path else "?"
                endpoint_full = f"{endpoint_path}{sep}{urlencode(query_params, doseq=True)}"
            else:
                endpoint_full = endpoint_path

            expected_status, resp_obj = _pick_expected_status(op.get("responses"))
            assertions: list[dict[str, Any]] = [
                {"type": "status", "op": "eq", "expected": expected_status}
            ]
            assertions.extend(_build_schema_assertion(doc, resp_obj, spec_type))

            payload_str = (
                json.dumps(body_payload, ensure_ascii=False)
                if has_body or method in ("post", "put", "patch")
                else "{}"
            )
            cases.append(
                {
                    "module": module,
                    "title": f"{op_summary}（正向用例）",
                    "category": "等价类划分",
                    "priority": "P1",
                    "method": method.upper(),
                    "endpoint": endpoint_full,
                    "payload_json": payload_str,
                    "headers_json": json.dumps(headers, ensure_ascii=False),
                    "auth_override_json": "{}",
                    "extract_rules_json": "[]",
                    "assertions_json": json.dumps(assertions, ensure_ascii=False),
                    "expected_status": expected_status,
                    "expected_contains": "",
                    "precondition": f"来源：{title} ({spec_type.upper()})",
                    "steps": f"调用 {method.upper()} {endpoint_full}，校验状态码 {expected_status} 及响应结构",
                    "expected_result": f"返回 HTTP {expected_status} 且满足契约断言",
                    "source": source_tag,
                }
            )

            if generate_negative_cases:
                has_security = bool(
                    op.get("security") if "security" in op else doc_security
                )
                req_fields = [
                    str(f)
                    for f in (body_schema.get("required") or [])
                    if isinstance(f, str)
                ]
                if has_body and isinstance(body_payload, dict) and (req_fields or body_payload):
                    neg_payload = dict(body_payload)
                    if req_fields:
                        neg_payload.pop(req_fields[0], None)
                        neg_desc = f"缺少必填字段 {req_fields[0]}"
                    else:
                        neg_payload = {}
                        neg_desc = "空请求体异常参数校验"
                    cases.append(
                        {
                            "module": module,
                            "title": f"{op_summary}（异常流：{neg_desc}）",
                            "category": "异常流测试",
                            "priority": "P2",
                            "method": method.upper(),
                            "endpoint": endpoint_full,
                            "payload_json": json.dumps(neg_payload, ensure_ascii=False),
                            "headers_json": json.dumps(headers, ensure_ascii=False),
                            "auth_override_json": "{}",
                            "extract_rules_json": "[]",
                            "assertions_json": json.dumps(
                                [{"type": "status", "op": "in", "expected": [400, 422]}],
                                ensure_ascii=False,
                            ),
                            "expected_status": 400,
                            "expected_contains": "",
                            "precondition": f"来源：{title} 异常边界生成",
                            "steps": f"构造{neg_desc}请求调用 {method.upper()} {endpoint_full}",
                            "expected_result": "返回 HTTP 400 或 422 参数校验错误",
                            "source": source_tag,
                        }
                    )
                elif has_security:
                    cases.append(
                        {
                            "module": module,
                            "title": f"{op_summary}（安全校验：未授权访问拦截）",
                            "category": "安全性测试",
                            "priority": "P2",
                            "method": method.upper(),
                            "endpoint": endpoint_full,
                            "payload_json": payload_str,
                            "headers_json": json.dumps(headers, ensure_ascii=False),
                            "auth_override_json": json.dumps({"auth_type": "none"}),
                            "extract_rules_json": "[]",
                            "assertions_json": json.dumps(
                                [{"type": "status", "op": "in", "expected": [401, 403]}],
                                ensure_ascii=False,
                            ),
                            "expected_status": 401,
                            "expected_contains": "",
                            "precondition": f"来源：{title} 安全鉴权测试",
                            "steps": f"剥离鉴权信息调用 {method.upper()} {endpoint_full}",
                            "expected_result": "返回 HTTP 401 或 403 拒绝未授权访问",
                            "source": source_tag,
                        }
                    )
                else:
                    cases.append(
                        {
                            "module": module,
                            "title": f"{op_summary}（边界异常：非法路径/参数校验）",
                            "category": "边界值分析",
                            "priority": "P2",
                            "method": method.upper(),
                            "endpoint": endpoint_full,
                            "payload_json": payload_str,
                            "headers_json": json.dumps(headers, ensure_ascii=False),
                            "auth_override_json": "{}",
                            "extract_rules_json": "[]",
                            "assertions_json": json.dumps(
                                [{"type": "status", "op": "in", "expected": [400, 404, 422]}],
                                ensure_ascii=False,
                            ),
                            "expected_status": 400,
                            "expected_contains": "",
                            "precondition": f"来源：{title} 边界值生成",
                            "steps": f"使用边界/异常参数调用 {method.upper()} {endpoint_full}",
                            "expected_result": "返回 HTTP 400/404/422 校验错误",
                            "source": source_tag,
                        }
                    )

    if not cases:
        raise ValueError("未在接口文档中解析到任何有效的 API 路径定义")

    return {
        "spec_type": spec_type,
        "title": title,
        "base_url": base_url,
        "cases": cases,
    }


def _postman_kv_list_to_dict(items: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not isinstance(items, list):
        return out
    for entry in items:
        if not isinstance(entry, dict) or entry.get("disabled"):
            continue
        k = str(entry.get("key", "")).strip()
        if not k:
            continue
        out[k] = entry.get("value", "")
    return out


def _convert_postman_auth(auth_obj: Any) -> dict[str, Any]:
    if not isinstance(auth_obj, dict):
        return {}
    atype = str(auth_obj.get("type", "") or "").strip().lower()
    if atype == "noauth":
        return {"auth_type": "none"}

    def _kv(section: Any) -> dict[str, str]:
        if isinstance(section, dict):
            return {str(k): str(v) for k, v in section.items()}
        if isinstance(section, list):
            res: dict[str, str] = {}
            for item in section:
                if isinstance(item, dict) and item.get("key"):
                    res[str(item["key"])] = str(item.get("value", ""))
            return res
        return {}

    if atype == "bearer":
        kv = _kv(auth_obj.get("bearer"))
        return {"auth_type": "bearer", "token": kv.get("token", "")}
    if atype == "basic":
        kv = _kv(auth_obj.get("basic"))
        return {
            "auth_type": "basic",
            "username": kv.get("username", ""),
            "password": kv.get("password", ""),
        }
    if atype == "apikey":
        kv = _kv(auth_obj.get("apikey"))
        return {
            "auth_type": "apikey",
            "in": kv.get("in", "header") or "header",
            "name": kv.get("key", "X-API-Key") or "X-API-Key",
            "value": kv.get("value", ""),
        }
    return {}


def _extract_postman_url(url_obj: Any) -> str:
    if isinstance(url_obj, str):
        raw = url_obj.strip()
        return raw or "/"
    if not isinstance(url_obj, dict):
        return "/"

    raw = str(url_obj.get("raw", "") or "").strip()
    if raw:
        return raw

    protocol = str(url_obj.get("protocol", "") or "").strip()
    host = url_obj.get("host")
    if isinstance(host, list):
        host_str = ".".join(str(h) for h in host if h)
    else:
        host_str = str(host or "").strip()

    path = url_obj.get("path")
    if isinstance(path, list):
        path_str = "/" + "/".join(str(p).lstrip("/") for p in path if str(p) != "")
    elif isinstance(path, str):
        path_str = path if path.startswith("/") else f"/{path}"
    else:
        path_str = "/"

    if host_str:
        prefix = f"{protocol}://{host_str}" if protocol else host_str
        base = f"{prefix.rstrip('/')}{path_str}"
    else:
        base = path_str

    queries = url_obj.get("query")
    if isinstance(queries, list):
        pairs = []
        for q in queries:
            if isinstance(q, dict) and not q.get("disabled") and q.get("key"):
                pairs.append(f"{q['key']}={q.get('value', '')}")
        if pairs:
            sep = "&" if "?" in base else "?"
            return f"{base}{sep}{'&'.join(pairs)}"
    return base


def _extract_postman_body(
    body_obj: Any, headers: dict[str, str]
) -> str:
    if not isinstance(body_obj, dict):
        return "{}"
    mode = str(body_obj.get("mode", "") or "").lower()
    if mode == "raw":
        raw_text = str(body_obj.get("raw", "") or "").strip()
        if not raw_text:
            return "{}"
        try:
            parsed = json.loads(raw_text)
            return json.dumps(parsed, ensure_ascii=False)
        except Exception:
            return raw_text
    if mode == "urlencoded":
        data = _postman_kv_list_to_dict(body_obj.get("urlencoded"))
        if not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        return json.dumps(data, ensure_ascii=False)
    if mode == "formdata":
        data = _postman_kv_list_to_dict(body_obj.get("formdata"))
        return json.dumps(data, ensure_ascii=False)
    return "{}"


def _parse_postman(
    doc: dict[str, Any],
    *,
    generate_negative_cases: bool = False,
) -> dict[str, Any]:
    info = doc.get("info") if isinstance(doc.get("info"), dict) else {}
    title = str(info.get("name", "") or "Postman 导入集合").strip()
    collection_auth = _convert_postman_auth(doc.get("auth"))

    base_url = ""
    variables = doc.get("variable")
    if isinstance(variables, list):
        for var in variables:
            if isinstance(var, dict) and str(var.get("key", "")).lower() in ("base_url", "baseurl", "host"):
                base_url = str(var.get("value", "") or "").strip()
                break

    cases: list[dict[str, Any]] = []

    def _walk(items: list[Any], folder_name: str, inherited_auth: dict[str, Any]) -> None:
        for item in items:
            if not isinstance(item, dict):
                continue
            item_name = str(item.get("name", "") or "").strip()
            item_auth = _convert_postman_auth(item.get("auth")) or inherited_auth

            if isinstance(item.get("item"), list):
                next_mod = item_name or folder_name
                _walk(item["item"], next_mod, item_auth)
                continue

            req = item.get("request")
            if req is None:
                continue
            if isinstance(req, str):
                req_dict: dict[str, Any] = {"method": "GET", "url": req}
            elif isinstance(req, dict):
                req_dict = req
            else:
                continue

            method = str(req_dict.get("method", "GET") or "GET").upper()
            endpoint = _extract_postman_url(req_dict.get("url"))
            headers = {
                str(k): str(v)
                for k, v in _postman_kv_list_to_dict(req_dict.get("header")).items()
            }
            req_auth = _convert_postman_auth(req_dict.get("auth")) or item_auth
            payload_str = _extract_postman_body(req_dict.get("body"), headers)

            expected_status = 200
            saved_resps = item.get("response")
            if isinstance(saved_resps, list) and saved_resps:
                first_resp = saved_resps[0]
                if isinstance(first_resp, dict) and isinstance(first_resp.get("code"), int):
                    expected_status = int(first_resp["code"])

            mod = folder_name or title or "接口导入"
            case_title = item_name or f"{method} {endpoint}"
            assertions = [{"type": "status", "op": "eq", "expected": expected_status}]

            cases.append(
                {
                    "module": mod,
                    "title": case_title,
                    "category": "等价类划分",
                    "priority": "P1",
                    "method": method,
                    "endpoint": endpoint,
                    "payload_json": payload_str,
                    "headers_json": json.dumps(headers, ensure_ascii=False),
                    "auth_override_json": json.dumps(req_auth, ensure_ascii=False) if req_auth else "{}",
                    "extract_rules_json": "[]",
                    "assertions_json": json.dumps(assertions, ensure_ascii=False),
                    "expected_status": expected_status,
                    "expected_contains": "",
                    "precondition": f"来源：{title} (Postman)",
                    "steps": f"调用 {method} {endpoint} 并校验响应状态码 {expected_status}",
                    "expected_result": f"返回 HTTP {expected_status}",
                    "source": "spec_postman",
                }
            )

            if generate_negative_cases:
                if req_auth and req_auth.get("auth_type") != "none":
                    cases.append(
                        {
                            "module": mod,
                            "title": f"{case_title}（安全校验：未授权访问拦截）",
                            "category": "安全性测试",
                            "priority": "P2",
                            "method": method,
                            "endpoint": endpoint,
                            "payload_json": payload_str,
                            "headers_json": json.dumps(headers, ensure_ascii=False),
                            "auth_override_json": json.dumps({"auth_type": "none"}),
                            "extract_rules_json": "[]",
                            "assertions_json": json.dumps(
                                [{"type": "status", "op": "in", "expected": [401, 403]}],
                                ensure_ascii=False,
                            ),
                            "expected_status": 401,
                            "expected_contains": "",
                            "precondition": f"来源：{title} (Postman 异常流生成)",
                            "steps": f"剥离鉴权后调用 {method} {endpoint}",
                            "expected_result": "返回 HTTP 401 或 403",
                            "source": "spec_postman",
                        }
                    )
                elif method in ("POST", "PUT", "PATCH"):
                    cases.append(
                        {
                            "module": mod,
                            "title": f"{case_title}（异常流：空请求体校验）",
                            "category": "异常流测试",
                            "priority": "P2",
                            "method": method,
                            "endpoint": endpoint,
                            "payload_json": "{}",
                            "headers_json": json.dumps(headers, ensure_ascii=False),
                            "auth_override_json": json.dumps(req_auth, ensure_ascii=False) if req_auth else "{}",
                            "extract_rules_json": "[]",
                            "assertions_json": json.dumps(
                                [{"type": "status", "op": "in", "expected": [400, 422]}],
                                ensure_ascii=False,
                            ),
                            "expected_status": 400,
                            "expected_contains": "",
                            "precondition": f"来源：{title} (Postman 异常流生成)",
                            "steps": f"发送空请求体调用 {method} {endpoint}",
                            "expected_result": "返回 HTTP 400 或 422",
                            "source": "spec_postman",
                        }
                    )

    _walk(doc.get("item") or [], "", collection_auth)
    if not cases:
        raise ValueError("未在 Postman Collection 中解析到任何有效请求")

    return {
        "spec_type": "postman",
        "title": title,
        "base_url": base_url,
        "cases": cases,
    }


def parse_spec_content(
    content: str,
    fmt: str = "auto",
    *,
    generate_negative_cases: bool = False,
) -> dict[str, Any]:
    """解析 OpenAPI 3.0.x / Swagger 2.0 (JSON/YAML) 或 Postman Collection v2.0/v2.1。"""
    norm_fmt = (fmt or "auto").strip().lower()
    doc = _parse_raw_document(content, norm_fmt)
    detected = _detect_format(doc, norm_fmt)
    if detected in ("openapi", "swagger"):
        return _parse_openapi_or_swagger(
            doc, detected, generate_negative_cases=generate_negative_cases
        )
    return _parse_postman(doc, generate_negative_cases=generate_negative_cases)

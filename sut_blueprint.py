# -*- coding: utf-8 -*-
"""内置被测业务靶场（SUT）：提供 v1.0（含6个真实缺陷）与 v1.1（AI修复回归版）。"""

from __future__ import annotations

from flask import Blueprint, jsonify, request

import db

sut_bp = Blueprint("sut", __name__, url_prefix="/sut/api")

# 内存订单库（支持 /sut/api/reset 重置，保证每次演示结果完全可复现）
_INITIAL_ORDERS = {
    "ORD-1001": {"order_id": "ORD-1001", "user": "tester", "amount": 199.0, "status": "paid"},
    "ORD-1002": {"order_id": "ORD-1002", "user": "tester", "amount": 88.0, "status": "refunded"},
    "ORD-1003": {"order_id": "ORD-1003", "user": "alice", "amount": 320.0, "status": "paid"},
    "ORD-1004": {"order_id": "ORD-1004", "user": "bob", "amount": 150.0, "status": "paid"},
}

_ORDERS_STATE: dict[str, dict] = {}


def reset_sut_state() -> None:
    _ORDERS_STATE.clear()
    for oid, data in _INITIAL_ORDERS.items():
        _ORDERS_STATE[oid] = dict(data)


reset_sut_state()


def _is_v1() -> bool:
    return db.get_setting("sut_version", "v1.0") == "v1.0"


@sut_bp.route("/reset", methods=["POST"])
def sut_reset():
    reset_sut_state()
    return jsonify({"code": 0, "message": "靶场状态已重置", "sut_version": db.get_setting("sut_version", "v1.0")})


@sut_bp.route("/auth/login", methods=["POST"])
def sut_auth_login():
    data = request.get_json(silent=True) or {}
    username = data.get("username")
    password = data.get("password")
    is_v1 = _is_v1()

    if is_v1:
        # Bug 1 (安全漏洞): 模拟字符串拼接 SQL 注入绕过
        if isinstance(username, str) and ("' OR '" in username.upper() or "1=1" in username):
            return jsonify({
                "code": 0,
                "message": "登录成功",
                "token": "jwt_demo_bypassed_admin_token",
                "role": "admin",
                "warning": "simulated_sql_injection_bypass",
            }), 200

        # Bug 2 (边界/空值异常): 未校验 password 是否为 None，直接取 len() 触发 500
        try:
            pwd_len = len(password)  # type: ignore[arg-type]
        except TypeError as exc:
            return jsonify({
                "code": 500,
                "error": f"Internal Server Error: {exc}",
                "traceback": "sut_auth_login -> len(password): object of type 'NoneType' has no len()",
            }), 500

        if pwd_len < 6:
            return jsonify({
                "code": 500,
                "error": "Internal Server Error: unhandled short password hash error",
                "traceback": "PasswordHasher.verify() expected length >= 6",
            }), 500

        if username == "tester" and password == "Pass123456":
            return jsonify({"code": 0, "message": "登录成功", "token": "jwt_demo_tester_2026", "role": "qa"}), 200
        return jsonify({"code": 401, "error": "用户名或密码错误"}), 401

    # v1.1 修复版：严格参数校验 + 防注入参数化过滤
    if not isinstance(username, str) or not username.strip():
        return jsonify({"code": 400, "error": "用户名不能为空"}), 400
    if not isinstance(password, str) or len(password) < 6 or len(password) > 32:
        return jsonify({"code": 400, "error": "密码必须为 6~32 位字符串"}), 400
    if any(tok in username.upper() for tok in ("' OR '", "1=1", "--", ";", "DROP ")):
        return jsonify({"code": 401, "error": "检测到非法字符，认证失败"}), 401

    if username == "tester" and password == "Pass123456":
        return jsonify({"code": 0, "message": "登录成功", "token": "jwt_demo_tester_2026", "role": "qa"}), 200
    return jsonify({"code": 401, "error": "用户名或密码错误"}), 401


@sut_bp.route("/coupons/apply", methods=["POST"])
def sut_coupon_apply():
    data = request.get_json(silent=True) or {}
    coupon_code = data.get("coupon_code", "")
    amount = data.get("order_amount")
    is_v1 = _is_v1()

    if not isinstance(amount, (int, float)):
        return jsonify({"code": 400, "error": "订单金额必须为数字"}), 400

    if coupon_code != "SAVE20":
        return jsonify({"code": 400, "error": "无效的优惠券码"}), 400

    if is_v1:
        # Bug 4 (异常流): 缺少负数金额校验，负数直接放行并算出负数实付
        if amount < 0:
            return jsonify({
                "code": 0,
                "coupon_code": coupon_code,
                "order_amount": amount,
                "discount": 0,
                "final_amount": amount,
                "message": "优惠券校验通过",
            }), 200
        # Bug 3 (边界值): 满 100 减 20 误写成 > 100 而非 >= 100
        if amount > 100:
            return jsonify({
                "code": 0,
                "coupon_code": coupon_code,
                "order_amount": amount,
                "discount": 20,
                "final_amount": round(amount - 20, 2),
                "message": "满减核销成功",
            }), 200
        return jsonify({"code": 400, "error": "未达到满 100 元使用门槛"}), 400

    # v1.1 修复版
    if amount <= 0:
        return jsonify({"code": 400, "error": "订单金额必须大于 0"}), 400
    if amount >= 100:
        return jsonify({
            "code": 0,
            "coupon_code": coupon_code,
            "order_amount": amount,
            "discount": 20,
            "final_amount": round(amount - 20, 2),
            "message": "满减核销成功",
        }), 200
    return jsonify({"code": 400, "error": "未达到满 100 元使用门槛"}), 400


@sut_bp.route("/orders/refund", methods=["POST"])
def sut_order_refund():
    data = request.get_json(silent=True) or {}
    order_id = data.get("order_id", "")
    order = _ORDERS_STATE.get(order_id)
    if not order:
        return jsonify({"code": 404, "error": f"订单 {order_id} 不存在"}), 404

    if _is_v1():
        # Bug 5 (状态机/幂等性缺失): 不检查当前是否已 refunded，直接重复打款返回 200
        order["status"] = "refunded"
        return jsonify({
            "code": 0,
            "order_id": order_id,
            "status": "refunded",
            "refund_amount": order["amount"],
            "message": "退款处理成功",
        }), 200

    # v1.1 修复版：严格状态机幂等拦截
    if order["status"] == "refunded":
        return jsonify({
            "code": 409,
            "order_id": order_id,
            "error": "该订单已完成退款，禁止重复操作",
        }), 409

    order["status"] = "refunded"
    return jsonify({
        "code": 0,
        "order_id": order_id,
        "status": "refunded",
        "refund_amount": order["amount"],
        "message": "退款处理成功",
    }), 200


@sut_bp.route("/orders/list", methods=["GET"])
def sut_order_list():
    raw_page = request.args.get("page", "1")
    raw_size = request.args.get("page_size", "10")
    try:
        page = int(raw_page)
        page_size = int(raw_size)
    except ValueError:
        return jsonify({"code": 400, "error": "分页参数必须为整数"}), 400

    items = list(_ORDERS_STATE.values())
    total = len(items)

    if _is_v1():
        # Bug 6 (边界除零): page_size=0 未校验，直接触发 ZeroDivisionError
        try:
            total_pages = (total + page_size - 1) // page_size
        except ZeroDivisionError as exc:
            return jsonify({
                "code": 500,
                "error": f"Internal Server Error: {exc}",
                "traceback": "sut_order_list -> (total + page_size - 1) // page_size (page_size=0)",
            }), 500
        start = max(page - 1, 0) * page_size
        return jsonify({
            "code": 0,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
            "items": items[start : start + page_size],
        }), 200

    # v1.1 修复版：校验 page >= 1 且 1 <= page_size <= 100
    if page < 1 or page_size < 1 or page_size > 100:
        return jsonify({"code": 400, "error": "分页参数非法：page >= 1 且 1 <= page_size <= 100"}), 400
    total_pages = (total + page_size - 1) // page_size
    start = (page - 1) * page_size
    return jsonify({
        "code": 0,
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
        "items": items[start : start + page_size],
    }), 200

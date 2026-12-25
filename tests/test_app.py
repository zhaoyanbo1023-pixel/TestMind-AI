# -*- coding: utf-8 -*-
"""TestMind AI 全链路自动化测试套件。"""

from __future__ import annotations

import io
import os
import sys

import pytest
from flask.testing import FlaskClient
from openpyxl import load_workbook

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)


class _AuthFlaskClient(FlaskClient):
    """自动附加 Bearer JWT 的测试客户端，保持既有回归用例断言零改动。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.auth_token: str | None = None

    def open(self, *args, **kwargs):
        if self.auth_token:
            headers = dict(kwargs.pop("headers", None) or {})
            if not any(str(k).lower() == "authorization" for k in headers):
                headers["Authorization"] = f"Bearer {self.auth_token}"
            kwargs["headers"] = headers
        return super().open(*args, **kwargs)


def _register_or_login_admin(flask_app, username: str = "reg_admin", password: str = "AdminPass123") -> _AuthFlaskClient:
    flask_app.test_client_class = _AuthFlaskClient
    c = flask_app.test_client()
    boot = c.get("/api/auth/bootstrap-status").get_json()
    if boot.get("needs_setup"):
        resp = c.post(
            "/api/auth/register",
            json={"username": username, "password": password, "display_name": "回归管理员"},
        )
        assert resp.status_code == 201
        c.auth_token = resp.get_json()["token"]
    else:
        resp = c.post("/api/auth/login", json={"username": username, "password": password})
        assert resp.status_code == 200
        c.auth_token = resp.get_json()["token"]
    return c


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test_testmind.db"
    monkeypatch.setenv("TESTMIND_DB_PATH", str(db_file))
    monkeypatch.setenv("TESTMIND_ENABLE_SCHEDULER", "0")
    import app as app_module
    import test_runner

    flask_app = app_module.create_app()
    flask_app.config["TESTING"] = True
    auth_client = _register_or_login_admin(flask_app)
    try:
        yield auth_client
    finally:
        test_runner.wait_for_pending_runs(timeout=10.0)


def test_health_is_public_and_clean(client):
    raw_client = client.application.test_client()
    raw_client.auth_token = None
    resp = raw_client.get("/api/health")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "ok"
    assert data["service"] == "TestMind AI"
    serialized = resp.get_data(as_text=True)
    for forbidden in ("api_key", "password", "users", "secret"):
        assert forbidden not in serialized.lower()


def test_dashboard_and_presets(client):
    resp = client.get("/api/dashboard")
    assert resp.status_code == 200
    data = resp.get_json()
    assert "kpis" in data and "trend" in data
    assert data["settings"]["sut_version"] == "v1.0"
    assert "method_coverage" in data["kpis"]
    assert "efficiency_gain" not in data["kpis"]

    presets = client.get("/api/presets").get_json()["presets"]
    assert len(presets) == 3


def test_ai_generate_preset_and_custom(client):
    # 1. 内置预设场景生成
    presets = client.get("/api/presets").get_json()["presets"]
    gen = client.post(
        "/api/ai/generate",
        json={"requirement": presets[0]["content"], "module": presets[0]["module"]},
    )
    assert gen.status_code == 200
    body = gen.get_json()
    assert body["engine_used"] == "local"
    assert len(body["cases"]) >= 4
    assert body["coverage"]["score"] == 100

    # 2. 自由输入自定义业务需求
    custom = client.post(
        "/api/ai/generate",
        json={
            "requirement": "【接口】POST /api/v1/points/redeem 积分兑换商品，单次最少兑换 500 积分，余额不足返回 400。",
            "module": "积分商城",
        },
    )
    assert custom.status_code == 200
    custom_body = custom.get_json()
    assert len(custom_body["cases"]) == 4
    assert any("500" in c["title"] for c in custom_body["cases"])


def test_full_lifecycle_v1_catch_bugs_diagnose_then_v1_1_regression(client):
    # 1. 一键加载全部 3 大模块演示用例（共 13 条）
    init_resp = client.post("/api/demo/init-suite")
    assert init_resp.status_code == 200
    assert len(init_resp.get_json()["cases"]) == 13

    # 2. 在 v1.0 缺陷靶场执行自动化测试，验证真实捕获 6 类典型缺陷（7条失败）
    run_v1 = client.post("/api/runner/execute", json={"module": "全部模块"})
    assert run_v1.status_code == 200
    run_v1_data = run_v1.get_json()
    assert run_v1_data["run"]["sut_version"] == "v1.0"
    assert run_v1_data["run"]["total"] == 13
    assert run_v1_data["run"]["failed"] >= 6
    assert run_v1_data["run"]["pass_rate"] < 60.0

    # 3. AI 一键诊断全部失败用例
    diag_resp = client.post("/api/ai/diagnose", json={"run_id": run_v1_data["run"]["id"]})
    assert diag_resp.status_code == 200
    defects = diag_resp.get_json()["defects"]
    assert len(defects) == run_v1_data["run"]["failed"] == 7
    assert [d["bug_code"] for d in defects] == [f"BUG-{i:03d}" for i in range(1, 8)]
    by_case = {d["case_code"]: d for d in defects}
    # TC-003 (密码长度 5 位) 不得误诊为 SQL 注入；TC-005 应精准诊断为 SQL 注入
    assert "SQL" not in by_case["TC-003"]["title"] and "SQL" not in by_case["TC-003"]["bug_type"]
    assert "SQL" in by_case["TC-005"]["title"] or "SQL" in by_case["TC-005"]["bug_type"]
    for d in defects:
        assert d["severity"] in ("P0", "P1", "P2")
        assert d["root_cause"]
        assert "+" in d["fix_code_diff"] or "-" in d["fix_code_diff"]

    # 3b. 重复执行 v1.0 并再次诊断，不应叠加旧批次缺陷卡片
    run_v1_again = client.post("/api/runner/execute", json={"module": "全部模块"}).get_json()
    diag_again = client.post("/api/ai/diagnose", json={"run_id": run_v1_again["run"]["id"]})
    assert diag_again.status_code == 200
    all_after_repeat = client.get("/api/defects").get_json()["defects"]
    assert len(all_after_repeat) == 7
    assert sorted(d["bug_code"] for d in all_after_repeat) == [f"BUG-{i:03d}" for i in range(1, 8)]

    # 4. 切换至 v1.1 AI 修复回归版，再次执行全部用例 -> 断言 100% 全部通过
    set_resp = client.post("/api/settings", json={"sut_version": "v1.1"})
    assert set_resp.status_code == 200
    assert set_resp.get_json()["settings"]["sut_version"] == "v1.1"

    run_v2 = client.post("/api/runner/execute", json={"module": "全部模块"})
    assert run_v2.status_code == 200
    run_v2_data = run_v2.get_json()
    assert run_v2_data["run"]["failed"] == 0
    assert run_v2_data["run"]["pass_rate"] == 100.0

    # 验证回归通过后原有 open 缺陷已自动流转为 verified
    all_defects = client.get("/api/defects").get_json()["defects"]
    assert all(d["status"] == "verified" for d in all_defects)

    # 5. 验证 Excel (.xlsx) / Markdown / HTML 报告导出
    xlsx_resp = client.get("/api/export/cases.xlsx")
    assert xlsx_resp.status_code == 200
    wb = load_workbook(io.BytesIO(xlsx_resp.data))
    ws = wb.active
    assert ws.max_row == 14  # 1 表头 + 13 条用例

    md_resp = client.get("/api/export/cases.md")
    assert md_resp.status_code == 200
    assert "| TC-001 |" in md_resp.get_data(as_text=True)

    html_resp = client.get(f"/api/export/report/{run_v1_again['run']['id']}.html")
    assert html_resp.status_code == 200
    html_text = html_resp.get_data(as_text=True)
    assert "TestMind AI 自动化测试质量报告" in html_text
    assert "BUG-001" in html_text


def test_web_slides_route(client):
    resp = client.get("/slides")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert body.count('class="slide ') == 8
    # 方案 A：仅封面与尾页为深色，其余 6 页内容页（含第 7 页演示过渡页）均为浅色
    assert body.count('class="slide slide-dark"') == 2
    assert body.count('class="slide slide-light"') == 6
    assert body.count("data-note=") == 8
    assert "https://cdn." not in body and "fonts.googleapis.com" not in body
    assert "-clamp(" not in body
    assert "height: 100dvh;" in body
    # Y 轴刻度、Diff 背景高亮、打印 PDF 规则、封面无操作提示
    for tick in ("100%", "75%", "50%", "25%", "0%"):
        assert f"<span>{tick}</span>" in body
    assert "diff-del" in body and "diff-add" in body
    assert "@media print" in body and "page-break-after: always" in body
    assert "按 → / 空格 翻页" not in body
    assert "TC-008" in body
    assert "round(amount - 20, 2)" in body
    assert "&lt; 1 s" in body
    assert "7 条失败" in body
    assert "5.4x" not in body
    assert "BUG-003" not in body
    assert "serverStatusBar" in body
    assert "/api/health" in body


def test_is_server_ready_unused_port():
    import app as app_module

    assert app_module._is_server_ready(59999, timeout=0.2) is False


def test_demo_reset_to_zero_state(tmp_path, monkeypatch):
    db_file = tmp_path / "reset_test.db"
    monkeypatch.setenv("TESTMIND_DB_PATH", str(db_file))
    monkeypatch.setenv("TESTMIND_ENABLE_SCHEDULER", "0")
    import app as app_module
    import test_runner

    try:
        flask_app = app_module.create_app()
        flask_app.config["TESTING"] = True
        c = _register_or_login_admin(flask_app)

        # 跑完一轮 v1.0 捕获 + 诊断 + v1.1 回归，产生完整历史数据
        c.post("/api/demo/init-suite")
        r1 = c.post("/api/runner/execute", json={"module": "全部模块"}).get_json()
        c.post("/api/ai/diagnose", json={"run_id": r1["run"]["id"]})
        c.post("/api/settings", json={"sut_version": "v1.1"})
        c.post("/api/runner/execute", json={"module": "全部模块"})

        # 一键回溯初始 0 数据状态
        reset_resp = c.post("/api/demo/reset")
        assert reset_resp.status_code == 200
        assert reset_resp.get_json()["settings"]["sut_version"] == "v1.0"

        dash = c.get("/api/dashboard").get_json()
        assert dash["kpis"]["total_cases"] == 0
        assert dash["kpis"]["latest_pass_rate"] == 0.0
        assert dash["kpis"]["total_defects"] == 0
        assert dash["kpis"]["open_defects"] == 0
        assert dash["kpis"]["method_coverage"] == "0%"
        assert dash["recent_runs"] == []
        assert len(c.get("/api/presets").get_json()["presets"]) == 3

        # 重启应用后不应重新植入基线运行记录（users 保留，需重新登录获取 Token）
        flask_app2 = app_module.create_app()
        flask_app2.config["TESTING"] = True
        c2 = _register_or_login_admin(flask_app2)
        assert c2.get("/api/dashboard").get_json()["recent_runs"] == []

        # 再次加载并执行，编号应从 TC-001 / RUN-001 重新开始
        cases = c2.post("/api/demo/init-suite").get_json()["cases"]
        assert cases[0]["case_code"] == "TC-001"
        run_after = c2.post("/api/runner/execute", json={"module": "全部模块"}).get_json()
        assert run_after["run"]["run_code"] == "RUN-001"
    finally:
        test_runner.wait_for_pending_runs(timeout=10.0)


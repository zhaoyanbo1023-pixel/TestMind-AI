# TestMind AI —— 本地化多项目智能软件测试与缺陷根因诊断平台

> 面向个人开发者与企业测试团队的本地化接口测试与 AI 缺陷诊断平台：零外部 CDN、零外部数据库依赖，离线开箱即用，打通「接口文档导入 / AI 生成 → 异步并发执行 → 跨接口变量串联与 5 维断言 → AI 根因诊断与修复 Diff → 定时巡检 / CI/CD / 多格式报告」完整闭环。

---

## 一、核心功能全景

1. **多项目与多环境隔离**
   - 支持创建独立项目空间与成员权限分配，不同项目间的接口用例、执行批次、缺陷单、定时任务与 Webhook 完全隔离。
   - 支持多测试环境配置（Base URL、自定义 Headers、`{{var}}` 模板变量、Bearer / Basic / API Key 加密鉴权），顶部一键切换项目与环境。

2. **接口文档导入与 AI 智能用例工坊**
   - **规范导入**：支持 **OpenAPI 3.0 / Swagger 2.0（JSON / YAML）** 与 **Postman Collection v2.0 / v2.1** 一键解析，可选自动生成异常流与边界测试用例。
   - **AI 用例工坊**：支持输入自然语言需求或结合接口上下文，按 **等价类划分 / 边界值分析 / 异常流测试 / 安全性测试** 四维测试方法生成结构化用例，支持批量保存与导出 `.xlsx` / `.md`。

3. **异步并发测试执行引擎与双版本靶场**
   - 基于 `ThreadPoolExecutor` 支持 **1–10 并发**执行，前端通过 `202` 异步任务响应与实时状态轮询追踪进度。
   - 支持 `extract_rules_json` 跨接口变量提取与 `{{var}}` 链路串联，提供 **5 维断言**：状态码、响应头、JSONPath、Schema 校验与响应耗时。
   - 内置双版本测试靶场（`v1.0` 缺陷版 / `v1.1` 修复回归版），方便本地验证与演示闭环。

4. **AI 缺陷根因诊断与多模型管理**
   - 支持配置多个 **OpenAI 兼容大模型**（DeepSeek / 通义千问 / OpenAI 等），提供增删改查与在线连通性测试。
   - 结合真实 HTTP 请求、响应报文与报错堆栈上下文，输出 **P0 / P1 / P2 严重级别、复现步骤、根因剖析与修复建议 Diff**；未配置 Key 或断网时自动降级为本地语义与规则引擎兜底。

5. **定时巡检、Webhook 与 CI/CD CLI**
   - **定时调度**：支持固定间隔（Interval）与 5 段式 Cron 后台定时巡检，支持手动立即触发。
   - **Webhook 触发**：为项目生成基于 SHA-256 校验的 Webhook 令牌，可直接对接 GitHub Actions / GitLab CI / Jenkins 触发回归测试。
   - **CI/CD CLI**：提供 `python app.py --cli` 命令行模式（`run` / `import-spec` / `export-report`），支持 `--fail-on-error` 门禁退出码，支持导出 **HTML / JSON / Markdown / Excel (`.xlsx`)** 四类测试报告。

6. **企业级安全、RBAC、审计与灾备**
   - **多用户与 RBAC**：支持注册与登录（首个注册用户自动成为 `admin`，后续注册默认为 `member`），基于 JWT 提供 `admin` / `member` / `viewer` 三级权限控制。
   - **凭据加密与脱敏**：使用 Fernet 对称加密持久化存储模型 API Key 与环境鉴权凭据，接口与页面仅返回脱敏值（如 `sk-****1234`），并通过 `redact_text` 对日志和错误输出进行敏感信息脱敏。
   - **审计与灾备**：记录关键操作至 `audit_logs` 审计表；支持整库 JSON 原子导出与导入恢复。

---

## 二、系统架构与技术栈解析

```mermaid
flowchart TB
    UI["原生前端 SPA (static/index.html, app.js, styles.css)"] --> API["Flask REST API & RBAC (app.py, security.py)"]
    CLI["CI/CD 命令行工具 (cli.py)"] --> Core
    API --> Core
    subgraph Core["核心业务引擎层"]
        Spec["接口文档解析 (spec_importer.py)"]
        AI["AI 用例生成与根因诊断 (ai_engine.py)"]
        Runner["异步并发执行与 5 维断言 (test_runner.py)"]
        Sched["定时调度引擎 (scheduler_service.py)"]
        Report["多格式报告导出 (report_exporter.py)"]
        Backup["整库备份与恢复 (backup_service.py)"]
        SUT["内置双版本靶场 (sut_blueprint.py)"]
    end
    Core --> DB["SQLite 14 表自动迁移存储 (db.py)"]
```

| 层级 | 技术选型 | 说明 |
| --- | --- | --- |
| Web 框架与接口 | Python 3.10+、Flask、Flask-CORS | RESTful API、SPA 静态托管、内置测试靶场 |
| 数据持久化 | SQLite (`sqlite3`) | 启动自动建表与平滑迁移（14 张业务与安全表），零外部数据库依赖 |
| 安全与认证 | `cryptography` (Fernet)、`PyJWT` | 密钥对称加密、密码哈希、JWT 鉴权、敏感文本脱敏 |
| 解析与导出 | `PyYAML`、`openpyxl`、`requests` | OpenAPI/Swagger/Postman 解析、HTTP 执行、Excel/HTML/MD/JSON 报告 |
| 前端实现 | 原生 HTML5 / CSS3 / ES6+ | 零外部 CDN 依赖，离线全功能运行 |
| 自动化测试 | `pytest` | 覆盖核心回归与企业级权限/安全/端到端场景（58 项用例） |

---

## 三、项目目录与模块解析

| 文件 / 目录 | 职责说明 |
| --- | --- |
| `app.py` | Flask 应用工厂、全部 REST API 路由、鉴权与审计封装、启动入口（含 `--cli` 分发） |
| `db.py` | SQLite 连接管理、14 张表初始化与自动迁移、项目/环境/用例/批次/缺陷/审计/模型 CRUD |
| `ai_engine.py` | 多模型配置解析、OpenAI 兼容接口调用、AI 用例生成与失败根因诊断（含本地规则兜底） |
| `test_runner.py` | `ThreadPoolExecutor` 异步并发执行器、模板渲染、变量提取与 5 维断言引擎 |
| `spec_importer.py` | OpenAPI 3.0 / Swagger 2.0 (JSON/YAML) 与 Postman v2.0/v2.1 解析及异常用例生成 |
| `scheduler_service.py` | 后台守护定时调度器，支持 Interval 与 5 段式 Cron 表达式解析及触发 |
| `security.py` | Fernet 密钥派生与加解密、密码哈希、JWT 签发校验、RBAC 装饰器与日志脱敏 |
| `report_exporter.py` | 用例导出（`.xlsx`/`.md`）与执行报告生成（HTML / JSON / Markdown / `.xlsx`） |
| `backup_service.py` | 整库快照敏感字段清洗、校验、原子级 JSON 导出与恢复 |
| `cli.py` | CI/CD 非交互式命令行工具（`run` / `import-spec` / `export-report`） |
| `sut_blueprint.py` | 内置双版本测试靶场蓝图（`v1.0` 缺陷版与 `v1.1` 修复回归版） |
| `static/` | 前端单页应用资源（`index.html`、`app.js`、`styles.css`、`slides.html`） |
| `tests/` | 自动化测试集（`test_app.py` 回归测试、`test_enterprise.py` 企业级能力与安全测试） |
| `requirements.txt` | Python 依赖清单 |
| `一键启动.bat` | Windows 一键环境检测与本地服务启动脚本 |

---

## 四、快速开始（安装与运行）

### 1. 安装依赖

```bash
pip install -r requirements.txt
```

### 2. 启动服务

- **Windows 一键启动**：双击根目录下的 `一键启动.bat`
- **命令行启动**：

```bash
python app.py
```

### 3. 访问与首次引导

1. 浏览器访问：`http://127.0.0.1:5000/`（若端口被占用，可通过 `TESTMIND_PORT` 指定）。
2. 首次启动会自动在 `data/` 下初始化 SQLite 数据库与本地加密密钥文件 `.secret.key`。
3. 在引导页注册首个管理员账号（自动赋予 `admin` 角色），登录后即可按顶部 **5 步日常引导清单** 完成项目创建、环境配置、文档导入、测试执行与 AI 诊断。

---

## 五、CLI 与 CI/CD 集成示例

`app.py --cli` 支持在无 Web 界面的流水线环境中直接运行测试与导出报告：

```bash
# 1. 导入 OpenAPI / Swagger / Postman 文档并生成异常流/边界用例
python app.py --cli import-spec --project PRJ-001 --file openapi.yaml --format auto --negative-cases

# 2. 并发执行测试套件、自动 AI 诊断失败用例、输出 HTML 报告并在存在失败时返回退出码 1
python app.py --cli run --project PRJ-001 --module 全部模块 --concurrency 4 --diagnose --format html --output report.html --fail-on-error

# 3. 导出指定历史执行批次为 Excel 报告
python app.py --cli export-report --run-id 1 --format xlsx --output run_1.xlsx
```

支持的报告格式（`--format`）：`json`、`md`、`html`、`xlsx`（导出 `xlsx` 时必须指定 `--output`）。

---

## 六、环境变量说明

| 变量名 | 默认值 / 说明 |
| --- | --- |
| `PORT` / `TESTMIND_PORT` | 服务监听端口，默认 `5000`（优先读取 `PORT`） |
| `TESTMIND_DB_PATH` | 自定义 SQLite 数据库文件路径（默认 `data/testmind.db`） |
| `TESTMIND_SECRET_KEY` | Fernet 凭据加密主密钥（未设置时自动读取/生成 `data/.secret.key`） |
| `TESTMIND_JWT_SECRET` | JWT 签名密钥（未设置时基于主密钥派生） |
| `TESTMIND_TOKEN_TTL_HOURS` | JWT 登录令牌有效期（小时），默认 `24` |
| `TESTMIND_ENABLE_SCHEDULER` | 设为 `0` 时禁用后台定时调度线程（CLI 与测试模式下自动禁用） |
| `TESTMIND_OPEN_BROWSER` | 设为 `1` 时启动后自动打开本地浏览器（`一键启动.bat` 默认启用） |
| `TESTMIND_OPEN_PATH` | 自动打开浏览器时的默认路径，默认 `/` |

---

## 七、核心 REST API 概览

| 模块 | 主要端点 |
| --- | --- |
| 认证与用户 | `/api/auth/bootstrap-status`、`/api/auth/register`、`/api/auth/login`、`/api/auth/me`、`/api/auth/change-password`、`/api/users` |
| 项目与环境 | `/api/projects`、`/api/projects/<id>/members`、`/api/environments`、`/api/dashboard` |
| 用例与导入 | `/api/cases`、`/api/cases/batch-save`、`/api/import/spec`、`/api/presets` |
| 执行与批次 | `/api/runner/execute`、`/api/runs`、`/api/runs/<id>`、`/api/runs/<id>/status` |
| AI 与缺陷 | `/api/ai/generate`、`/api/ai/diagnose`、`/api/defects` |
| 调度与 Webhook | `/api/schedules`、`/api/schedules/<id>/trigger`、`/api/webhooks`、`/api/webhooks/trigger/<token>` |
| 模型、报告与运维 | `/api/models`、`/api/settings`、`/api/export/cases.*`、`/api/export/report/<id>.*`、`/api/audit-logs`、`/api/backup/export`、`/api/backup/import` |

---

## 八、安全设计与自动化测试

### 安全与密钥管理

- 模型 API Key 与环境鉴权凭据在入库前均使用 Fernet 加密，前端展示与导出自动脱敏；
- 生产环境部署建议显式配置环境变量 `TESTMIND_SECRET_KEY` 与 `TESTMIND_JWT_SECRET`，避免依赖本地 `data/.secret.key` 文件；
- `.gitignore` 已默认排除 `data/*.db`、`data/.secret.key`、`.env` 等运行时敏感文件，请勿将本地数据库或密钥提交至公开仓库。

### 运行自动化测试

```bash
# Windows CMD / PowerShell（不生成 __pycache__ 与 .pytest_cache）
set PYTHONDONTWRITEBYTECODE=1 && python -m pytest -p no:cacheprovider -q
```

当前测试集包含 `tests/test_app.py` 与 `tests/test_enterprise.py` 共 **58 项测试**，覆盖接口回归、并发执行、RBAC 权限隔离、凭据加密脱敏、定时调度、Webhook、CLI 与备份恢复等核心路径。

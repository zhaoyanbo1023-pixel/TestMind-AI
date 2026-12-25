# -*- coding: utf-8 -*-
"""生成「TestMind AI」24号项目汇报 8 页宽屏 PPTX（含原生图表与演讲者备注）。"""

from __future__ import annotations

import os
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Inches, Pt

# 配色体系（与 Web 系统 Precision Lab 一致：深色封面/过渡/收尾 + 浅色正文三明治结构）
C_NAVY = RGBColor(0x0F, 0x17, 0x2A)       # 深海主底色
C_NAVY_CARD = RGBColor(0x1E, 0x29, 0x3B)  # 深色页卡片底
C_LIGHT_BG = RGBColor(0xF8, 0xFA, 0xFC)   # 浅色正文底
C_WHITE = RGBColor(0xFF, 0xFF, 0xFF)
C_BORDER = RGBColor(0xE2, 0xE8, 0xF0)
C_TEXT = RGBColor(0x0F, 0x17, 0x2A)
C_BODY = RGBColor(0x33, 0x41, 0x55)
C_MUTED = RGBColor(0x64, 0x74, 0x8B)
C_LIGHT_MUTED = RGBColor(0x94, 0xA3, 0xB8)
C_TEAL = RGBColor(0x0D, 0x94, 0x88)       # 主强调色
C_TEAL_SOFT = RGBColor(0xCC, 0xFB, 0xF1)
C_INDIGO = RGBColor(0x4F, 0x46, 0xE5)     # AI 辅助色
C_INDIGO_SOFT = RGBColor(0xEE, 0xF2, 0xFF)
C_ROSE = RGBColor(0xE1, 0x1D, 0x48)       # 缺陷警示色
C_ROSE_SOFT = RGBColor(0xFF, 0xE4, 0xE6)
C_EMERALD = RGBColor(0x10, 0xB9, 0x81)
C_AMBER = RGBColor(0xD9, 0x77, 0x06)

FONT_CN = "Microsoft YaHei"
FONT_EN = "Calibri"


def set_bg(slide, color: RGBColor) -> None:
    bg = slide.background
    fill = bg.fill
    fill.solid()
    fill.fore_color.rgb = color


def add_box(
    slide,
    left: float,
    top: float,
    width: float,
    height: float,
    fill_color: RGBColor,
    border_color: RGBColor | None = None,
    rounded: bool = True,
):
    shape_type = MSO_SHAPE.ROUNDED_RECTANGLE if rounded else MSO_SHAPE.RECTANGLE
    shape = slide.shapes.add_shape(
        shape_type, Inches(left), Inches(top), Inches(width), Inches(height)
    )
    shape.fill.solid()
    shape.fill.fore_color.rgb = fill_color
    if border_color is not None:
        shape.line.color.rgb = border_color
        shape.line.width = Pt(1)
    else:
        shape.line.fill.background()
    if rounded:
        try:
            shape.adjustments[0] = 0.06
        except Exception:
            pass
    return shape


def add_circle_badge(
    slide,
    left: float,
    top: float,
    size: float,
    fill_color: RGBColor,
    text: str,
    text_color: RGBColor = C_WHITE,
    font_size: int = 16,
):
    oval = slide.shapes.add_shape(
        MSO_SHAPE.OVAL, Inches(left), Inches(top), Inches(size), Inches(size)
    )
    oval.fill.solid()
    oval.fill.fore_color.rgb = fill_color
    oval.line.fill.background()
    tf = oval.text_frame
    tf.word_wrap = False
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    p = tf.paragraphs[0]
    p.alignment = PP_ALIGN.CENTER
    run = p.add_run()
    run.text = text
    run.font.name = FONT_EN
    run.font.size = Pt(font_size)
    run.font.bold = True
    run.font.color.rgb = text_color
    return oval


def add_text(
    slide,
    left: float,
    top: float,
    width: float,
    height: float,
    text: str,
    font_size: int = 15,
    color: RGBColor = C_BODY,
    bold: bool = False,
    align: PP_ALIGN = PP_ALIGN.LEFT,
    font_name: str = FONT_CN,
    line_spacing: float = 1.25,
):
    tb = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
    tf = tb.text_frame
    tf.word_wrap = True
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = Inches(0.04)
    lines = text.split("\n")
    for i, line in enumerate(lines):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = align
        p.line_spacing = line_spacing
        run = p.add_run()
        run.text = line
        run.font.name = font_name
        run.font.size = Pt(font_size)
        run.font.bold = bold
        run.font.color.rgb = color
    return tb


def add_header(slide, kicker: str, title: str, dark: bool = False) -> None:
    add_text(
        slide,
        0.65,
        0.42,
        8.0,
        0.35,
        kicker,
        font_size=12,
        color=C_TEAL if not dark else C_TEAL_SOFT,
        bold=True,
        font_name=FONT_EN,
    )
    add_text(
        slide,
        0.65,
        0.74,
        12.0,
        0.65,
        title,
        font_size=32,
        color=C_WHITE if dark else C_TEXT,
        bold=True,
    )


def add_footer(slide, page_no: int, dark: bool = False) -> None:
    col = C_LIGHT_MUTED if dark else C_MUTED
    add_text(slide, 0.65, 7.0, 6.0, 0.32, "TestMind AI · 24号项目汇报", font_size=10, color=col)
    add_text(
        slide, 11.4, 7.0, 1.3, 0.32, f"{page_no} / 8", font_size=10, color=col, align=PP_ALIGN.RIGHT, font_name=FONT_EN
    )


def set_notes(slide, text: str) -> None:
    notes_slide = slide.notes_slide
    notes_slide.notes_text_frame.text = text


def build_deck(output_path: str) -> None:
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank_layout = prs.slide_layouts[6]

    # ==================== Slide 1: 深色封面 ====================
    s1 = prs.slides.add_slide(blank_layout)
    set_bg(s1, C_NAVY)

    # 极简几何视觉圆环装饰（右侧）
    deco1 = s1.shapes.add_shape(MSO_SHAPE.OVAL, Inches(9.3), Inches(1.1), Inches(4.6), Inches(4.6))
    deco1.fill.solid()
    deco1.fill.fore_color.rgb = RGBColor(0x16, 0x26, 0x42)
    deco1.line.fill.background()

    deco2 = s1.shapes.add_shape(MSO_SHAPE.OVAL, Inches(10.1), Inches(2.0), Inches(3.0), Inches(3.0))
    deco2.fill.solid()
    deco2.fill.fore_color.rgb = RGBColor(0x11, 0x3A, 0x4A)
    deco2.line.fill.background()

    # 顶部标签胶囊
    pill = add_box(s1, 0.85, 1.25, 3.6, 0.44, RGBColor(0x13, 0x4E, 0x4A))
    tf_p = pill.text_frame
    tf_p.vertical_anchor = MSO_ANCHOR.MIDDLE
    p_p = tf_p.paragraphs[0]
    p_p.alignment = PP_ALIGN.CENTER
    r_p = p_p.add_run()
    r_p.text = "AI + 软件测试全流程融合项目"
    r_p.font.name = FONT_CN
    r_p.font.size = Pt(13)
    r_p.font.bold = True
    r_p.font.color.rgb = C_TEAL_SOFT

    add_text(s1, 0.85, 2.0, 9.2, 1.3, "TestMind AI", font_size=54, color=C_WHITE, bold=True, font_name=FONT_EN)
    add_text(
        s1,
        0.85,
        3.1,
        9.4,
        0.85,
        "智能测试用例生成、自动化执行与缺陷诊断平台",
        font_size=28,
        color=RGBColor(0xE2, 0xE8, 0xF0),
        bold=True,
    )
    add_text(
        s1,
        0.85,
        4.15,
        8.6,
        0.75,
        "需求解析  ·  四维测试设计  ·  双版本靶场实测  ·  AI 根因剖析与修复建议",
        font_size=16,
        color=C_LIGHT_MUTED,
    )

    # 底部汇报信息卡片
    add_box(s1, 0.85, 5.55, 7.6, 0.9, C_NAVY_CARD)
    add_text(
        s1,
        1.1,
        5.75,
        7.1,
        0.55,
        "24号项目汇报（5分钟功能演示）   ｜   人工智能工坊",
        font_size=14,
        color=RGBColor(0xCB, 0xD5, 0xE1),
    )
    set_notes(
        s1,
        "开场（0:00-0:20）：各位老师、同学大家好！今天我汇报的项目是 TestMind AI——一款结合人工智能与软件测试工程的智能测试与缺陷诊断平台。接下来我会用前 2 分 10 秒介绍核心设计，中间 2 分 20 秒切入系统界面完成全流程实操演示，最后 30 秒总结致谢。",
    )

    # ==================== Slide 2: 背景与痛点 + 大数字标语 ====================
    s2 = prs.slides.add_slide(blank_layout)
    set_bg(s2, C_LIGHT_BG)
    add_header(s2, "01 / BACKGROUND & VALUE", "传统软件测试三大痛点与 AI 赋能价值")

    pains = [
        ("01", C_ROSE, "用例设计耗时长", "需求文档多为自然语言，人工梳理等价类、边界值、异常与安全场景易遗漏且耗时数小时。", "< 1 s", "13 条四维用例秒级生成"),
        ("02", C_AMBER, "回归验证重复繁琐", "每次代码修改都要手工重测核心接口，边界条件和幂等状态机很难持续全面覆盖。", "< 50 ms", "一键自动化全量接口回归"),
        ("03", C_INDIGO, "缺陷定位依赖经验", "接口报错后需人工对照日志与代码排查根因，缺陷单编写与修复沟通成本高。", "Auto Diff", "AI 根因剖析与修复代码建议"),
    ]
    for i, (num, col, title, desc, big_stat, stat_label) in enumerate(pains):
        x = 0.65 + i * 4.15
        add_box(s2, x, 1.75, 3.85, 4.75, C_WHITE, C_BORDER)
        add_circle_badge(s2, x + 0.28, 2.05, 0.56, col, num, font_size=15)
        add_text(s2, x + 0.28, 2.78, 3.3, 0.45, title, font_size=20, color=C_TEXT, bold=True)
        add_text(s2, x + 0.28, 3.32, 3.3, 1.35, desc, font_size=14, color=C_BODY, line_spacing=1.35)

        add_box(s2, x + 0.28, 4.95, 3.3, 1.25, C_LIGHT_BG, C_BORDER)
        add_text(s2, x + 0.42, 5.08, 3.0, 0.6, big_stat, font_size=28, color=col, bold=True, font_name=FONT_EN)
        add_text(s2, x + 0.42, 5.72, 3.0, 0.35, stat_label, font_size=13, color=C_MUTED, bold=True)

    add_footer(s2, 2)
    set_notes(
        s2,
        "痛点与价值（0:20-0:45）：在实际软件研发中，测试环节常面临三大难题：手写测试用例容易漏掉边界与安全场景、版本迭代后回归测试重复枯燥、定位 500 报错和写缺陷单很耗精力。TestMind AI 把 AI 能力嵌入到这三个关键环节，实现全流程提效。",
    )

    # ==================== Slide 3: 四步闭环架构 + 双引擎设计 ====================
    s3 = prs.slides.add_slide(blank_layout)
    set_bg(s3, C_LIGHT_BG)
    add_header(s3, "02 / SYSTEM ARCHITECTURE", "四步闭环架构与双引擎高可用设计")

    steps = [
        ("1", C_INDIGO, "需求解析与用例工坊", "输入自然语言需求\n四维方法生成用例\n支持 Excel / MD 导出"),
        ("2", C_TEAL, "自动化测试执行引擎", "真实接口请求与断言\n状态码与关键字校验\n实时耗时与差异比对"),
        ("3", C_ROSE, "AI 缺陷根因诊断台", "解析报错响应与堆栈\n定级 P0/P1 与复现步骤\n生成修复代码 Diff"),
        ("4", C_EMERALD, "回归验证与质量报告", "v1.1 靶场一键回归\n缺陷自动流转已验证\n可视化 HTML 报告（可打印 PDF）"),
    ]
    for i, (num, col, stitle, sdesc) in enumerate(steps):
        x = 0.65 + i * 3.1
        add_box(s3, x, 1.85, 2.75, 2.8, C_WHITE, C_BORDER)
        add_circle_badge(s3, x + 0.22, 2.1, 0.5, col, num, font_size=15)
        add_text(s3, x + 0.22, 2.74, 2.32, 0.45, stitle, font_size=16, color=C_TEXT, bold=True)
        add_text(s3, x + 0.22, 3.25, 2.32, 1.2, sdesc, font_size=13, color=C_BODY, line_spacing=1.35)
        if i < 3:
            add_text(s3, x + 2.77, 2.95, 0.32, 0.5, "→", font_size=22, color=C_MUTED, bold=True, align=PP_ALIGN.CENTER)

    # 底部双引擎高可用架构卡片
    add_box(s3, 0.65, 5.0, 12.03, 1.65, C_WHITE, C_BORDER)
    add_circle_badge(s3, 0.95, 5.38, 0.68, C_NAVY, "AI", font_size=18)
    add_text(s3, 1.85, 5.2, 4.5, 0.4, "双引擎智能调度（零翻车保障）", font_size=18, color=C_TEXT, bold=True)
    add_text(
        s3,
        1.85,
        5.68,
        10.5,
        0.78,
        "在线模式：无缝接入 DeepSeek / 通义千问 / OpenAI 等任意 OpenAI 兼容大模型 API，并内置连通性检测。\n"
        "离线稳态模式：断网或未配置 API Key 时自动启用本地语义解析与规则分析引擎，确保 100% 稳定运行与演示。",
        font_size=14,
        color=C_BODY,
        line_spacing=1.35,
    )

    add_footer(s3, 3)
    set_notes(
        s3,
        "系统架构（0:45-1:10）：系统采用四步闭环设计：需求生成用例、引擎自动执行、AI 诊断缺陷、回归导出报告。特别值得一提的是我们的双引擎设计：既支持配置 DeepSeek、通义千问等真实大模型 API，又内置了本地智能引擎兜底，哪怕答辩现场断网也能 100% 流畅演示。",
    )

    # ==================== Slide 4: 核心功能一 · AI 智能用例生成 ====================
    s4 = prs.slides.add_slide(blank_layout)
    set_bg(s4, C_LIGHT_BG)
    add_header(s4, "03 / AI TEST CASE STUDIO", "核心功能一：融合软件测试方法论的 AI 用例工坊")

    # 左栏：2x2 测试方法卡片
    methods = [
        ("等价类划分", C_TEAL, "自动拆分有效与无效输入区间，保障正常业务主路径与异常拦截全覆盖。"),
        ("边界值分析", C_INDIGO, "精准识别数值临界点（如满100元、密码6位、分页=0），专抓 Off-by-one 缺陷。"),
        ("异常流测试", C_AMBER, "构造缺失字段、空值 null、负数金额与重复提交状态机测试，防 500 崩溃。"),
        ("安全性测试", C_ROSE, "自动注入 SQL 注入（' OR '1'='1）与非法字符载荷，守住接口认证防线。"),
    ]
    for idx, (mtitle, mcol, mdesc) in enumerate(methods):
        col_i = idx % 2
        row_i = idx // 2
        x = 0.65 + col_i * 3.05
        y = 1.75 + row_i * 2.45
        add_box(s4, x, y, 2.85, 2.2, C_WHITE, C_BORDER)
        add_circle_badge(s4, x + 0.22, y + 0.22, 0.42, mcol, "✓", font_size=14)
        add_text(s4, x + 0.75, y + 0.24, 1.9, 0.4, mtitle, font_size=16, color=C_TEXT, bold=True)
        add_text(s4, x + 0.22, y + 0.82, 2.42, 1.2, mdesc, font_size=13, color=C_BODY, line_spacing=1.3)

    # 右栏：结构化用例输出预览卡片
    add_box(s4, 6.95, 1.75, 5.73, 4.65, C_WHITE, C_BORDER)
    add_text(s4, 7.25, 2.0, 5.1, 0.42, "AI 生成结构化可执行用例示例（优惠券满100减20）", font_size=15, color=C_TEXT, bold=True)

    sample_cases = [
        ("TC-006", "P0", C_TEAL, "等价类：150 元核销成功（实付 130）", "POST /sut/api/coupons/apply → 预期 200"),
        ("TC-008", "P0", C_INDIGO, "边界值：100 元应享满减（实付 80）", "POST /sut/api/coupons/apply → 预期 200"),
        ("TC-009", "P0", C_ROSE, "异常流：-50 元必须拦截（预期 400）", "POST /sut/api/coupons/apply → 预期 400"),
    ]
    for i, (code, pri, pcol, ctitle, cep) in enumerate(sample_cases):
        cy = 2.6 + i * 1.12
        add_box(s4, 7.25, cy, 5.13, 0.96, C_LIGHT_BG, C_BORDER)
        add_circle_badge(s4, 7.4, cy + 0.26, 0.44, pcol, pri, font_size=12)
        add_text(s4, 7.98, cy + 0.14, 4.25, 0.38, f"{code} · {ctitle}", font_size=13, color=C_TEXT, bold=True)
        add_text(s4, 7.98, cy + 0.56, 4.25, 0.32, cep, font_size=11, color=C_MUTED, font_name=FONT_EN)

    add_text(
        s4,
        7.25,
        5.96,
        5.13,
        0.35,
        "支持一键保存至 SQLite 用例库、在线筛选删除及导出标准 Excel (.xlsx) / Markdown",
        font_size=12,
        color=C_TEAL,
        bold=True,
    )

    add_footer(s4, 4)
    set_notes(
        s4,
        "核心功能一（1:10-1:30）：在 AI 用例工坊中，我们不是让 AI 随意写几句描述，而是严格结合软件测试的等价类、边界值、异常流和安全性四大方法，直接输出带请求参数与预期状态码的可执行用例，还能一键导出规范的 Excel 用例表。",
    )

    # ==================== Slide 5: 核心功能二 · 自动化执行与原生对比图表 ====================
    s5 = prs.slides.add_slide(blank_layout)
    set_bg(s5, C_LIGHT_BG)
    add_header(s5, "04 / AUTOMATED EXECUTION & REGRESSION", "核心功能二：真实接口自动化执行与双版本靶场回归")

    # 左侧说明卡
    add_box(s5, 0.65, 1.75, 4.95, 4.85, C_WHITE, C_BORDER)
    add_text(s5, 0.92, 2.02, 4.4, 0.45, "内置双版本业务靶场（真实捕获缺陷）", font_size=18, color=C_TEXT, bold=True)
    add_text(
        s5,
        0.92,
        2.6,
        4.4,
        1.7,
        "v1.0 待测缺陷版：\n7 条失败用例覆盖 6 类高频缺陷（含 2 条密码校验用例）——SQL 注入、空/短密码 500、满100边界 > 误写、负数金额、重复退款、分页除零崩溃。",
        font_size=14,
        color=C_BODY,
        line_spacing=1.35,
    )
    add_text(
        s5,
        0.92,
        4.4,
        4.4,
        1.3,
        "v1.1 AI 修复回归版：\n一键切换至应用 AI 修复方案后的靶场版本，全量 13 条用例一键重跑，通过率由 46.2% 跃升至 100%！",
        font_size=14,
        color=C_TEAL,
        bold=True,
        line_spacing=1.35,
    )
    add_text(
        s5,
        0.92,
        5.92,
        4.4,
        0.45,
        "全量 13 条接口用例执行耗时 < 50 ms",
        font_size=13,
        color=C_INDIGO,
        bold=True,
    )

    # 右侧：原生 python-pptx 分组柱状图
    add_box(s5, 5.9, 1.75, 6.78, 4.85, C_WHITE, C_BORDER)
    chart_data = CategoryChartData()
    chart_data.categories = ["用户认证模块", "优惠券核销模块", "订单管理模块", "全量综合通过率"]
    chart_data.add_series("v1.0 待测缺陷版 (%)", (40.0, 50.0, 50.0, 46.2))
    chart_data.add_series("v1.1 AI修复回归版 (%)", (100.0, 100.0, 100.0, 100.0))

    chart_shape = s5.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(6.15), Inches(1.95), Inches(6.3), Inches(4.45), chart_data
    )
    chart = chart_shape.chart
    chart.has_title = True
    chart.chart_title.text_frame.text = "v1.0 缺陷捕获 vs v1.1 回归验证通过率对比 (%)"
    chart.chart_title.text_frame.paragraphs[0].font.size = Pt(14)
    chart.chart_title.text_frame.paragraphs[0].font.bold = True
    chart.chart_title.text_frame.paragraphs[0].font.name = FONT_CN
    chart.chart_title.text_frame.paragraphs[0].font.color.rgb = C_TEXT

    chart.has_legend = True
    chart.legend.position = XL_LEGEND_POSITION.BOTTOM
    chart.legend.include_in_layout = False
    chart.legend.font.size = Pt(11)
    chart.legend.font.name = FONT_CN

    plot = chart.plots[0]
    plot.has_data_labels = True
    plot.data_labels.font.size = Pt(10)
    plot.data_labels.font.bold = True
    plot.data_labels.font.color.rgb = C_BODY

    series_colors = [C_ROSE, C_TEAL]
    for idx, s in enumerate(chart.series):
        s.format.fill.solid()
        s.format.fill.fore_color.rgb = series_colors[idx]

    val_axis = chart.value_axis
    val_axis.minimum_scale = 0.0
    val_axis.maximum_scale = 115.0
    val_axis.tick_labels.font.size = Pt(10)
    val_axis.tick_labels.font.color.rgb = C_MUTED
    chart.category_axis.tick_labels.font.size = Pt(11)
    chart.category_axis.tick_labels.font.name = FONT_CN
    chart.category_axis.tick_labels.font.color.rgb = C_BODY

    add_footer(s5, 5)
    set_notes(
        s5,
        "核心功能二（1:30-1:50）：为了让演示不只是静态页面，我们在后端内置了一套真实的双版本被测业务靶场。v1.0 埋设了 6 类经典线上 Bug，13 条用例能跑出 7 条失败并全部抓出来；修复后切到 v1.1 一键回归，通过率从 46.2% 直接拉满到 100%。",
    )

    # ==================== Slide 6: 核心功能三 · AI 缺陷根因诊断案例 ====================
    s6 = prs.slides.add_slide(blank_layout)
    set_bg(s6, C_LIGHT_BG)
    add_header(s6, "05 / AI DEFECT DIAGNOSIS", "核心功能三：AI 缺陷根因剖析与修复代码建议")

    # 左侧：真实失败抓包现场
    add_box(s6, 0.65, 1.75, 5.45, 4.85, C_WHITE, C_BORDER)
    add_circle_badge(s6, 0.92, 2.0, 0.46, C_ROSE, "!", font_size=18)
    add_text(s6, 1.52, 2.02, 4.3, 0.45, "自动化断言失败现场（真实抓包）", font_size=17, color=C_TEXT, bold=True)

    add_box(s6, 0.92, 2.60, 4.9, 1.95, C_NAVY)
    add_text(
        s6,
        1.08,
        2.70,
        4.6,
        1.75,
        "POST /sut/api/coupons/apply\n"
        "Request:\n"
        '  {"coupon_code": "SAVE20", "order_amount": 100}\n'
        "Expected: HTTP 200 (final_amount = 80)\n"
        "Actual:   HTTP 400\n"
        '  {"error": "未达到满 100 元使用门槛"}',
        font_size=11,
        color=RGBColor(0xE2, 0xE8, 0xF0),
        font_name="Courier New",
        line_spacing=1.22,
    )

    add_box(s6, 0.92, 4.78, 4.9, 1.55, C_ROSE_SOFT)
    add_text(s6, 1.1, 4.90, 4.55, 0.36, "断言差异摘要", font_size=14, color=C_ROSE, bold=True)
    add_text(
        s6,
        1.1,
        5.30,
        4.55,
        0.95,
        "状态码不符：预期 HTTP 200，实际返回 HTTP 400；\n响应体缺少预期关键字 '80'。\n传统排查需翻阅源码定位条件分支。",
        font_size=13,
        color=C_TEXT,
        line_spacing=1.32,
    )

    # 右侧：AI 诊断输出卡
    add_box(s6, 6.4, 1.75, 6.28, 4.85, C_WHITE, C_BORDER)
    add_circle_badge(s6, 6.68, 2.0, 0.46, C_INDIGO, "AI", font_size=14)
    add_text(s6, 7.28, 2.02, 5.1, 0.45, "AI 自动生成结构化缺陷单与代码 Diff", font_size=17, color=C_TEXT, bold=True)

    add_text(
        s6,
        6.68,
        2.62,
        5.7,
        0.4,
        "缺陷单示例（TC-008）· 优惠券边界值缺陷 [P1]",
        font_size=15,
        color=C_ROSE,
        bold=True,
    )
    add_text(
        s6,
        6.68,
        3.12,
        5.7,
        1.2,
        "AI 根因剖析：后端门槛判断误将包含边界的 order_amount >= 100 写为严格大于 > 100，导致恰好满 100 元订单被误拦截。\n修复建议：修正比较运算符并补充 99.99 / 100 / 100.01 三点回归。",
        font_size=13,
        color=C_BODY,
        line_spacing=1.35,
    )

    add_box(s6, 6.68, 4.52, 5.7, 1.82, C_NAVY)
    add_text(
        s6,
        6.85,
        4.64,
        5.35,
        1.58,
        "- if amount > 100:\n"
        "+ if amount >= 100:\n"
        "      return jsonify({\n"
        '          "code": 0, "final_amount": round(amount - 20, 2)\n'
        "      }), 200",
        font_size=11,
        color=RGBColor(0x6E, 0xE7, 0xB7),
        font_name="Courier New",
        line_spacing=1.28,
    )

    add_footer(s6, 6)
    set_notes(
        s6,
        "核心功能三（1:50-2:10）：当自动化测试抓到失败用例后，AI 缺陷诊断台会直接分析请求、响应与堆栈，自动定级、写出复现步骤和根因，甚至直接给出红绿对比的修复代码 Diff，大幅缩短研发与测试的沟通闭环。",
    )

    # ==================== Slide 7: 深色现场演示过渡页 ====================
    s7 = prs.slides.add_slide(blank_layout)
    set_bg(s7, C_NAVY)
    add_header(s7, "06 / LIVE SYSTEM DEMO", "系统界面现场功能演示 · LIVE DEMO", dark=True)

    demo_items = [
        ("01", C_TEAL, "总览看板一览", "查看 KPI 指标、通过率趋势与四维方法覆盖分布"),
        ("02", C_INDIGO, "AI 智能生成用例", "一键填入需求，实时生成结构化用例并导出 Excel"),
        ("03", C_ROSE, "v1.0 实测抓 Bug", "一键执行 13 条接口用例，捕获 7 条失败（覆盖 6 类典型缺陷）"),
        ("04", C_EMERALD, "AI 诊断与 v1.1 回归", "生成修复代码 Diff，切 v1.1 验证 100% 通过并预览报告"),
    ]
    for i, (num, col, dtitle, ddesc) in enumerate(demo_items):
        x = 0.65 + (i % 2) * 6.18
        y = 1.9 + (i // 2) * 2.25
        add_box(s7, x, y, 5.85, 1.9, C_NAVY_CARD)
        add_circle_badge(s7, x + 0.3, y + 0.35, 0.6, col, num, font_size=17)
        add_text(s7, x + 1.12, y + 0.32, 4.45, 0.45, dtitle, font_size=20, color=C_WHITE, bold=True)
        add_text(s7, x + 1.12, y + 0.88, 4.45, 0.78, ddesc, font_size=14, color=RGBColor(0xCB, 0xD5, 0xE1), line_spacing=1.35)

    add_text(
        s7,
        0.65,
        6.35,
        12.0,
        0.45,
        "演示地址：http://127.0.0.1:5000（本地一键启动，零外网依赖）",
        font_size=15,
        color=C_TEAL_SOFT,
        bold=True,
        align=PP_ALIGN.CENTER,
    )
    add_footer(s7, 7, dark=True)
    set_notes(
        s7,
        "现场演示切换（2:10-4:30）：接下来我直接切换到浏览器中的 TestMind AI 系统界面，带大家完整走一遍这 4 个核心步骤！（此时 Alt+Tab 切到浏览器 http://127.0.0.1:5000 按演示脚本操作）。",
    )

    # ==================== Slide 8: 深色总结与展望 ====================
    s8 = prs.slides.add_slide(blank_layout)
    set_bg(s8, C_NAVY)
    add_header(s8, "07 / SUMMARY & ROADMAP", "项目价值总结与后续演进方向", dark=True)

    summary_cards = [
        ("AI + 软测深度融合", C_TEAL, "覆盖需求分析、用例设计、自动执行、缺陷诊断全链路，而非单一问答玩具。"),
        ("真实可验证闭环", C_INDIGO, "内置双版本业务靶场与 pytest 自动化验证，缺陷捕获与修复回归直观可见。"),
        ("后续演进路线", C_EMERALD, "拓展 Playwright UI 视觉巡检、对接 GitLab CI/CD 流水线、接入企业需求 RAG 知识库。"),
    ]
    for i, (st, col, sd) in enumerate(summary_cards):
        x = 0.65 + i * 4.15
        add_box(s8, x, 1.9, 3.85, 2.85, C_NAVY_CARD)
        add_circle_badge(s8, x + 0.3, 2.18, 0.55, col, str(i + 1), font_size=16)
        add_text(s8, x + 0.3, 2.88, 3.25, 0.45, st, font_size=19, color=C_WHITE, bold=True)
        add_text(s8, x + 0.3, 3.42, 3.25, 1.15, sd, font_size=14, color=RGBColor(0xCB, 0xD5, 0xE1), line_spacing=1.35)

    add_text(
        s8,
        0.65,
        5.35,
        12.033,
        0.75,
        "感谢各位老师与同学的聆听！",
        font_size=26,
        color=C_WHITE,
        bold=True,
        align=PP_ALIGN.CENTER,
    )
    add_footer(s8, 8, dark=True)
    set_notes(
        s8,
        "总结收尾（4:30-5:00）：总结一下，TestMind AI 实现了 AI 与软件测试的完整业务闭环，既能真实抓 Bug，又能给修复建议并自动回归。未来我们计划进一步扩展到 Web UI 自动化巡检与 CI/CD 集成。我的汇报到此结束，感谢各位老师和同学，欢迎提问！",
    )

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    prs.save(output_path)
    print(f"PPTX_GENERATED: {output_path} ({len(prs.slides)} slides)")


if __name__ == "__main__":
    out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "TestMind-AI项目汇报.pptx")
    build_deck(out)

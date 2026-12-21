# -*- coding: utf-8 -*-
"""生成旅游知识库低保真原型 .pen 文件（7 页）。"""
import json
import os
import random
import string

_used = set()


def nid():
    while True:
        s = ''.join(random.choice(string.ascii_letters + string.digits) for _ in range(5))
        if s not in _used and s[0].isalpha():
            _used.add(s)
            return s


FONT = "Microsoft YaHei"


def T(content, size=13, color="#333333", weight="normal", fill_w=True, name=None,
      width=None, align=None, lh=None):
    n = {"type": "text", "id": nid(), "name": name or ("txt-" + str(content)[:10]),
         "fill": color, "content": content, "fontFamily": FONT,
         "fontSize": size, "fontWeight": weight}
    if fill_w:
        n["textGrowth"] = "fixed-width"
        n["width"] = "fill_container"
    elif width is not None:
        n["width"] = width
    if align:
        n["textAlign"] = align
    if lh:
        n["lineHeight"] = lh
    return n


def S(color="#D9D9D9", thickness=1, side=None):
    return {"align": "inside",
            "thickness": thickness if side is None else {side: thickness},
            "fill": color}


def F(name, children=None, width=None, height=None, vertical=False, gap=None,
      padding=None, fill=None, stroke=None, corner=None, justify=None, align=None,
      x=None, y=None, abs_pos=False, clip=False):
    n = {"type": "frame", "id": nid(), "name": name}
    if abs_pos:
        n["layout"] = "none"
        n["x"] = 0 if x is None else x
        n["y"] = 0 if y is None else y
    elif vertical:
        n["layout"] = "vertical"
    if width is not None:
        n["width"] = width
    if height is not None:
        n["height"] = height
    if gap is not None:
        n["gap"] = gap
    if padding is not None:
        n["padding"] = padding
    if fill is not None:
        n["fill"] = fill
    if corner is not None:
        n["cornerRadius"] = corner
    if stroke is not None:
        n["stroke"] = stroke
    if justify:
        n["justifyContent"] = justify
    if align:
        n["alignItems"] = align
    if clip:
        n["clip"] = True
    n["children"] = list(children or [])
    return n


def btn(text, primary=False, danger=False):
    fill = "#E8E8E8" if primary else ("#F5E6E6" if danger else "#FFFFFF")
    return F("按钮-" + text, [T(text, 13, "#222222", "600" if primary else "normal", fill_w=False)],
             padding=[8, 14], fill=fill, stroke=S("#9A9A9A"), corner=4,
             justify="center", align="center")


def tag(text, kind="wait"):
    fill = {"ok": "#E6EFE6", "wait": "#FFFFFF", "off": "#EFEFEF"}.get(kind, "#FFFFFF")
    color = {"ok": "#2F6B2F", "wait": "#555555", "off": "#777777"}.get(kind, "#333333")
    return F("状态-" + text, [T(text, 12, color, fill_w=False)], padding=[3, 8], fill=fill,
             stroke=S("#BBBBBB"), corner=3, align="center")


def field(name, text, width=180, hint=False):
    color = "#888888" if hint else "#333333"
    return F(name, [T(text, 13, color)], width=width, height=36, padding=[0, 10],
             fill="#FFFFFF", stroke=S("#BDBDBD"), corner=3, align="center")


def section_title(text, note=None):
    kids = [T(text, 15, "#222222", "600", fill_w=False)]
    if note:
        kids.append(T(note, 12, "#777777", fill_w=False))
    return F("标题-" + text, kids, gap=10, align="center")


# ---------------- 通用页面骨架 ----------------
def admin_page(name, menu_active, breadcrumb, title, header_right, body_children,
               status_bar=None, height=1320, breadcrumb_right=None):
    menu = [("资料管理", menu_active == "资料管理"),
            ("知识单元", menu_active == "知识单元"),
            ("（范围外功能不做入口）", None)]
    menu_nodes = []
    for m, active in menu:
        if active is None:
            continue
        menu_nodes.append(T(m, 14, "#111111" if active else "#666666",
                            "600" if active else "normal", name="menu-" + m))
    sidebar = F("左侧导航", [
        T("旅游知识库 · 管理端", 18, "#222222", "600"),
        T("资料与知识单元管理", 12, "#888888"),
        F("菜单", menu_nodes, width="fill_container", vertical=True, gap=8, padding=[14, 0, 0, 0]),
    ], width=220, height="fill_container", vertical=True, gap=8, padding=[24, 16],
        fill="#F5F5F5", stroke=S("#D9D9D9", side="right"))

    cr_kids = [T(breadcrumb, 12, "#888888", name="面包屑")]
    if breadcrumb_right is not None:
        cr_kids.append(breadcrumb_right)
    main_kids = [
        F("面包屑行", cr_kids, width="fill_container", justify="space_between", align="center"),
        F("页头", [
            T(title, 22, "#222222", "600", fill_w=False, name="页面标题"),
            F("页头操作区", header_right, gap=10, align="center"),
        ], width="fill_container", justify="space_between", align="center"),
        F("页面主体", body_children, width="fill_container", vertical=True, gap=14),
    ]
    if status_bar:
        main_kids.append(status_bar)
    main = F("主内容区", main_kids,
             width="fill_container", height="fill_container", vertical=True, gap=14, padding=[20, 24],
             fill="#FFFFFF")

    return F(name, [sidebar, main], width=1440, height=height,
             fill="#FFFFFF", clip=True)


def page_footer_note(title, lines):
    kids = [T(title, 13, "#333333", "600", fill_w=False)]
    for l in lines:
        kids.append(T("· " + l, 12, "#555555"))
    return F("页面标注（评审说明，非界面元素）", kids, width="fill_container", vertical=True,
             gap=6, padding=[14, 16], fill="#FAFAFA", stroke=S("#BBBBBB"), corner=4)


def bottom_note(text):
    return F("底部流程与跳转说明", [T(text, 12, "#555555")], width="fill_container",
             padding=[10, 16], fill="#F7F7F7", stroke=S("#CCCCCC", thickness=1), corner=4)


def state_box(title, lines):
    """生成一个竖向状态说明框（状态示例卡片）。

    竖向框内包含标题文本和多行说明文本；说明文本默认使用
    fill_container 宽度，因此竖向框自身也必须设置 width="fill_container"
    才能让子文本正确撑满，避免布局检查 R2 命中。
    """
    kids = [T(title, 13, "#333333", "600", fill_w=False)]
    for l in lines:
        kids.append(T(l, 12, "#555555"))
    return F("状态示例-" + title, kids, width="fill_container", vertical=True, gap=6, padding=[12, 14],
             fill="#FFFFFF", stroke=S("#BDBDBD", thickness=1), corner=4)


def table(cols, rows, widths, row_h=48):
    """cols: list[str]; rows: list[list[list[node]|node|str]]"""
    head = F("表头", [], width="fill_container", height=42, fill="#F3F3F3",
             stroke=S("#E0E0E0", side="bottom"))
    for i, (c, w) in enumerate(zip(cols, widths)):
        head["children"].append(F("表头-" + c, [T(c, 13, "#333333", "600", fill_w=False)],
                                  width=w, height="fill_container", padding=[0, 12], align="center",
                                  stroke=S("#E6E6E6", side="right") if i < len(cols) - 1 else None))
    body_rows = []
    for ri, r in enumerate(rows):
        row = F("数据行" + str(ri + 1), [], width="fill_container", height=row_h, fill="#FFFFFF",
                stroke=S("#EFEFEF", side="bottom"))
        for ci, (cell, w) in enumerate(zip(r, widths)):
            if isinstance(cell, str):
                cell_nodes = [T(cell, 13, "#333333")]
            elif isinstance(cell, dict) and cell.get("type") == "text":
                cell_nodes = [cell]
            elif isinstance(cell, list):
                cell_nodes = cell
            else:
                cell_nodes = [cell]
            # 有竖分隔线的单元格
            row["children"].append(F("行%d列%d" % (ri + 1, ci + 1), cell_nodes, width=w,
                                     height="fill_container",
                                     padding=[6, 12], align="center",
                                     gap=6,
                                     stroke=S("#F0F0F0", side="right") if ci < len(cols) - 1 else None))
        body_rows.append(row)
    return F("数据表格", [head] + body_rows, width="fill_container", vertical=True)

# =====================================================================
# 页面 1：旅游资料列表页
# =====================================================================
def page_material_list():
    h = 1280
    filter_block = F("筛选区", [
        section_title("资料检索", "按资料名、分类、解析状态、更新时间区间筛选"),
        F("筛选行", [
            field("筛选-资料名", "资料名称：请输入资料名称", 220, hint=True),
            field("筛选-分类", "分类：全部分类 ▼", 170, hint=False),
            field("筛选-状态", "解析状态：全部状态 ▼", 180, hint=False),
            field("筛选-更新时间", "更新时间：开始日期 ~ 结束日期", 240, hint=False),
            btn("查询", primary=True),
            btn("重置"),
        ], gap=10, align="center"),
        T("分类选项：全部分类 / 交通 / 景点 / 线路 / 美食 / 酒店（固定五类，无子分类）；状态选项：全部状态 / 待解析 / 解析中 / 解析完成 / 解析失败。", 12, "#777777"),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FAFAFA",
        stroke=S("#D9D9D9"), corner=4)

    cols = ["资料名称", "分类", "格式", "大小", "版本", "解析状态", "更新时间", "操作"]
    widths = [230, 80, 70, 80, 55, 130, 140, 130]
    rows = [
        ["上海交通指南", "交通", ".md", "12.4 KB", "v1", tag("解析完成", "ok"), "2026-12-21 10:05", [btn("查看详情")]],
        ["西湖景点介绍", "景点", ".md", "8.1 KB", "v2", [tag("解析失败", "wait"), T("失败原因：文件编码无法识别", 12, "#AA4444")], "2026-12-20 16:30", [btn("查看详情")]],
        ["成都美食清单", "美食", ".pdf（PDF 可选）", "1.2 MB", "v1", [tag("解析中 60%", "wait")], "2026-12-21 10:20", [btn("查看详情")]],
        ["三亚酒店推荐", "酒店", ".md", "15.0 KB", "v1", tag("待解析", "wait"), "2026-12-21 10:22", [btn("查看详情")]],
        ["西南多日游线路", "线路", ".md", "9.6 KB", "v1", tag("解析完成", "ok"), "2026-12-19 09:10", [btn("查看详情")]],
    ]
    table_node = F("资料列表区", [
        F("列表标题行", [T("旅游资料列表", 15, "#222222", "600", fill_w=False),
                         T("共 5 条资料；解析状态来自 import_job 任务状态；资料不提供删除/替换/编辑。", 12, "#777777")],
          width="fill_container", justify="space_between", align="center"),
        table(cols, rows, widths),
        F("分页区", [
            T("共 5 条", 12, "#777777", fill_w=False),
            F("分页按钮", [btn("上一页"), btn("1", primary=True), btn("下一页")], gap=6, align="center"),
        ], width="fill_container", justify="space_between", align="center"),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FFFFFF",
        stroke=S("#D9D9D9"), corner=4)

    states = F("空态与加载态示例", [
        section_title("空态 / 加载态 / 错误态示例"),
        F("状态并排", [
            state_box("空态（无匹配资料）", ["暂无符合条件的资料。", "可调整筛选条件后重试，或点击右上角 [+ 上传资料] 新增资料。"]),
            state_box("加载态", ["正在加载资料列表……", "（列表区显示骨架占位，按钮置灰）"]),
            state_box("错误态", ["资料列表加载失败：请检查网络或服务状态后重试。", "页面提供 [重试] 按钮。"]),
        ], width="fill_container", gap=12, align="top"),
    ], width="fill_container", vertical=True, gap=10)

    note = page_footer_note("页面标注（评审说明，非界面元素）", [
        "页面名称：旅游资料列表页；路径建议 /admin/materials。",
        "筛选字段：资料名称、分类（五类固定）、解析状态、更新时间区间；[查询] 刷新列表，[重置] 清空条件。",
        "列表字段：资料名称、分类、格式、大小、版本、解析状态、更新时间、操作。",
        "顶部操作：[+ 上传资料] → 资料上传页；行操作 [查看详情] → 资料详情页。",
        "解析失败时状态列补充失败原因；解析中显示进度（来自 import_job 任务状态，不新增资料状态枚举）。",
        "页面不提供资料删除、替换、编辑入口。",
    ])
    body = [
        filter_block, table_node, states, note,
    ]
    return admin_page("旅游资料列表页", "资料管理", "资料管理 / 旅游资料列表",
                      "旅游资料列表", [btn("+ 上传资料", primary=True)], body,
                      status_bar=bottom_note("跳转：资料列表页 →[+ 上传资料] 资料上传页；→[查看详情] 资料详情页；→左侧菜单 [知识单元] 知识单元列表页。"))


# =====================================================================
# 页面 2：资料上传页
# =====================================================================
def page_material_upload():
    form = F("上传表单区", [
        section_title("上传旅游资料", "带 * 为必填项；资料格式以 Markdown 为主，PDF 可选。"),
        F("表单项-分类", [
            T("资料分类 *", 13, "#333333", fill_w=False, width=110),
            F("分类单选组", [tag("○ 交通"), tag("○ 景点"), tag("○ 线路"), tag("○ 美食"), tag("○ 酒店")], gap=8, align="center"),
        ], gap=10, align="center"),
        T("每次上传只能选择一个分类；分类固定五类，不设子分类。", 12, "#777777"),
        F("表单项-名称", [
            T("资料名称 *", 13, "#333333", fill_w=False, width=110),
            field("输入-资料名称", "请输入资料名称（如：上海交通指南）", 420, hint=True),
        ], gap=10, align="center"),
        F("表单项-说明", [
            T("资料说明", 13, "#333333", fill_w=False, width=110),
            F("输入-资料说明", [T("选填：补充资料内容说明", 13, "#888888")], width=520, height=70,
              padding=[8, 10], fill="#FFFFFF", stroke=S("#BDBDBD"), corner=3),
        ], gap=10, align="start"),
        F("表单项-文件", [
            T("上传文件 *", 13, "#333333", fill_w=False, width=110),
            F("文件拖拽选择区", [
                T("点击选择文件，或将 Markdown 文件拖拽到此处", 13, "#555555", align="center"),
                T("支持 .md（Markdown 为主）；.pdf（PDF 可选，是否启用解析待确认）", 12, "#888888", align="center"),
                T("已选择文件：未选择文件", 12, "#555555", align="center"),
            ], width=520, height=110, vertical=True, gap=8, padding=[16, 12], fill="#FAFAFA",
              stroke=S("#BDBDBD", thickness=1), justify="center", align="center"),
        ], gap=10, align="start"),
        T("文件格式与大小以上传校验为准；资料上传后自动进入解析，解析在后台进行。", 12, "#777777"),
        F("表单操作", [btn("提交", primary=True), btn("取消")], gap=10, align="center"),
    ], width=860, vertical=True, gap=12, padding=[16, 20], fill="#FFFFFF", stroke=S("#D9D9D9"), corner=4)

    states = F("上传结果提示示例", [
        section_title("上传结果提示（状态示例）"),
        F("状态并排", [
            state_box("上传成功 → 已创建解析任务", [
                "资料已上传，已创建解析任务。",
                "当前解析状态：待解析（import_job：待执行）",
                "操作：[查看资料详情] [返回资料列表]",
            ]),
            state_box("上传失败 / 校验失败", [
                "未选择文件：请选择要上传的资料文件。",
                "格式不支持：仅支持 Markdown（.md），PDF 可选。",
                "未选择分类：请选择资料分类。",
            ]),
            state_box("解析失败（资料详情页可见）", [
                "解析状态：解析失败",
                "失败原因：文件编码无法识别",
                "处理：重新上传该资料（生成新版本 v2）。",
            ]),
        ], width="fill_container", gap=12, align="top"),
    ], width="fill_container", vertical=True, gap=10)

    note = page_footer_note("页面标注（评审说明，非界面元素）", [
        "页面名称：资料上传页（旅游资料上传页）；路径建议 /admin/materials/upload。",
        "表单字段：资料分类（必填，五类固定）、资料名称（必填）、资料说明（选填）、上传文件（必填，Markdown 为主，PDF 可选）。",
        "[提交]：提交后创建资料并投递解析任务，解析状态流转 待解析 → 解析中 → 解析完成 / 解析失败（import_job 任务状态）。",
        "[取消] → 返回资料列表页。",
        "重新上传同一资料：生成新版本（v1 → v2 递增）；旧版本已发布知识单元自动下架（保留记录），新解析出的知识单元为“待发布”。",
        "本页不提供资料编辑、删除、替换入口；解析失败通过重新上传触发重新解析。",
    ])
    body = [
        form, states, note,
    ]
    return admin_page("资料上传页", "资料管理", "资料管理 / 资料上传",
                      "资料上传", [btn("← 返回资料列表")], body,
                      status_bar=bottom_note("跳转：资料上传页 →[提交] 创建资料并投递解析任务（待解析，import_job 待执行）；→[查看资料详情] 资料详情页；→[取消]/[返回资料列表] 资料列表页。"))


# =====================================================================
# 页面 3：资料详情页
# =====================================================================
def page_material_detail():
    kv_fields = [("资料名称", "上海交通指南"), ("资料ID", "mat_0001"),
                 ("分类", "交通（transport）"), ("版本", "v1"),
                 ("文件格式", ".md（Markdown）"), ("文件大小", "12.4 KB"),
                 ("原始文件名", "shanghai_transport_guide.md"), ("解析状态", "解析完成"),
                 ("解析完成时间", "2026-12-21 10:05"), ("更新时间", "2026-12-21 10:05"),
                 ("资料说明", "上海市内交通与机场往返说明（示例资料）")]
    kv_rows = []
    for i in range(0, len(kv_fields), 2):
        pair = kv_fields[i:i + 2]
        cells = []
        for k, v in pair:
            cells.append(T(k, 13, "#777777", fill_w=False, width=100))
            cells.append(T(v, 13, "#222222"))
        while len(cells) < 4:
            cells.append(F("占位", [], width="fill_container"))
        # 字段行横向排列：左右各一组“字段名 + 值”，字段值文本为 fill_container，
        # 因此字段行自身需 width="fill_container" 才能撑满基本信息网格
        kv_rows.append(F("字段行" + str(i // 2 + 1), cells, width="fill_container", gap=10, align="center"))
    base_card = F("资料基本信息区", [
        section_title("基本信息", "字段来自 TravelMaterial；版本记录保留不删。"),
        F("基本信息网格", kv_rows, width="fill_container", vertical=True, gap=10),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FFFFFF",
        stroke=S("#D9D9D9"), corner=4)

    job_area = F("解析任务区（import_job 状态）", [
        section_title("解析任务状态", "来自 import_job 任务状态：待执行 / 执行中 / 成功 / 失败；不新增资料或知识单元状态枚举。"),
        F("任务信息行", [
            T("解析任务：import_job（类型=parse）", 13, "#333333", fill_w=False),
            tag("任务状态：成功", "ok"),
            T("进度：100%", 13, "#333333", fill_w=False),
            T("耗时：12 秒", 13, "#333333", fill_w=False),
        ], gap=12, align="center"),
        T("失败原因占位：—（解析成功时无失败原因；失败时显示 parse_error，如“文件编码无法识别”，可重新上传触发重新解析）。", 12, "#777777"),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FAFAFA",
        stroke=S("#D9D9D9"), corner=4)

    unit_cols = ["编号", "标题", "分类", "发布状态", "更新时间", "chunk_id", "操作"]
    unit_widths = [80, 210, 70, 100, 140, 110, 120]
    unit_rows = [
        ["KU-0001", "浦东机场到市区交通", "交通", tag("待发布", "wait"), "2026-12-21 10:05", "—（空）", [btn("查看详情")]],
        ["KU-0002", "虹桥枢纽换乘说明", "交通", tag("已发布", "ok"), "2026-12-21 10:05", "chk_9f2a…", [btn("查看详情")]],
        ["KU-0003", "上海地铁购票方式", "交通", tag("已下架", "off"), "2026-12-20 15:10", "chk_3b1c…", [btn("查看详情")]],
    ]
    unit_area = F("解析结果-知识单元列表区", [
        F("列表标题行", [
            T("解析结果：知识单元列表", 15, "#222222", "600", fill_w=False),
            T("共 3 个知识单元：待发布 1 / 已发布 1 / 已下架 1；仅“已发布”可被用户端问答使用。", 12, "#777777"),
        ], width="fill_container", justify="space_between", align="center"),
        table(unit_cols, unit_rows, unit_widths),
        F("查看全部入口", [btn("查看全部知识单元 →")], justify="end"),
        T("知识单元状态枚举仅：待发布 / 已发布 / 已下架；发布过程由 import_job 任务状态表达。", 12, "#777777"),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FFFFFF",
        stroke=S("#D9D9D9"), corner=4)

    states = F("资料详情状态示例", [
        section_title("状态示例"),
        F("状态并排", [
            state_box("解析中（资料解析状态）", ["解析状态：解析中", "进度：60%", "来自 import_job 任务状态（执行中）。"]),
            state_box("解析失败（资料解析状态）", ["解析状态：解析失败", "失败原因：文件编码无法识别", "操作：[重新上传（生成新版本）]。"]),
            state_box("重新上传后（新版本）", ["资料版本：v1 → v2", "旧版本已发布知识单元自动下架（保留记录）", "新解析出的知识单元：待发布"]),
        ], width="fill_container", gap=12, align="top"),
    ], width="fill_container", vertical=True, gap=10)

    note = page_footer_note("页面标注（评审说明，非界面元素）", [
        "页面名称：资料详情页；路径建议 /admin/materials/:id。",
        "基本信息字段：资料名称、资料ID、分类、版本、文件格式、文件大小、原始文件名 file_name、解析状态、解析完成时间、更新时间、资料说明。",
        "解析任务区：解析任务任务状态、进度、失败原因（来自 import_job 任务状态，不新增知识单元状态枚举）。",
        "解析后的知识单元列表：编号、标题、分类、发布状态、更新时间、chunk_id、操作（查看详情 → 知识单元详情页）。",
        "[查看全部知识单元] → 知识单元列表页，并带入来源资料筛选条件。",
        "[重新上传（生成新版本）]（仅页头右侧一处）：版本 v1 → v2 递增；旧版本已发布知识单元自动下架并删除向量、清理缓存；新知识单元为“待发布”。",
        "知识内容只读，不提供编辑、删除入口。",
    ])
    body = [
        base_card, job_area, unit_area, states, note,
    ]
    return admin_page("资料详情页", "资料管理", "资料管理 / 资料详情",
                      "资料详情", [btn("← 返回资料列表"), btn("重新上传（生成新版本）")], body,
                      status_bar=bottom_note("跳转：资料详情页 →[查看详情] 知识单元详情页；→[查看全部知识单元] 知识单元列表页（带来源资料筛选）；→[重新上传] 资料上传页（生成新版本）；→[返回资料列表] 资料列表页。"))


# =====================================================================
# 页面 4：知识单元列表页
# =====================================================================
def page_unit_list():
    filter_block = F("筛选区", [
        section_title("知识单元检索", "按来源资料、分类、发布状态、关键词筛选"),
        F("筛选行", [
            field("筛选-来源资料", "来源资料：全部资料 ▼", 190, hint=False),
            field("筛选-分类", "分类：全部分类 ▼", 150, hint=False),
            field("筛选-发布状态", "发布状态：全部状态 ▼", 170, hint=False),
            field("筛选-关键词", "关键词：标题 / 内容", 190, hint=True),
            btn("查询", primary=True),
            btn("重置"),
        ], gap=10, align="center"),
        T("分类：全部分类 / 交通 / 景点 / 线路 / 美食 / 酒店；发布状态：全部状态 / 待发布 / 已发布 / 已下架。", 12, "#777777"),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FAFAFA",
        stroke=S("#D9D9D9"), corner=4)

    def job_hint(text, color="#777777"):
        return T("索引任务：" + text, 12, color)

    cols = ["编号", "标题", "来源资料", "分类", "版本", "发布状态", "更新时间", "chunk_id", "操作"]
    widths = [70, 190, 180, 55, 45, 150, 115, 95, 150]
    rows = [
        ["KU-0001", "浦东机场到市区交通", "上海交通指南", "交通", "v1", [tag("待发布", "wait"), job_hint("待执行")], "2026-12-21 10:05", "—（空）", [btn("发布", primary=True), btn("查看")]],
        ["KU-0002", "虹桥枢纽换乘说明", "上海交通指南", "交通", "v1", [tag("已发布", "ok"), job_hint("成功")], "2026-12-21 10:05", "chk_9f2a…", [btn("下架"), btn("查看")]],
        ["KU-0003", "上海地铁购票方式", "上海交通指南", "交通", "v1", tag("已下架", "off"), "2026-12-20 15:10", "chk_3b1c…", [btn("查看")]],
        ["KU-0004", "西湖开放时间与游玩看点", "西湖景点介绍", "景点", "v2", [tag("待发布", "wait"), job_hint("失败（可重试）", "#AA4444")], "2026-12-21 11:20", "—（空）", [btn("发布", primary=True), btn("查看")]],
        ["KU-0005", "成都三日游线路安排", "西南多日游线路", "线路", "v1", [tag("待发布", "wait"), job_hint("执行中")], "2026-12-19 09:10", "—（空）", [btn("发布", primary=True), btn("查看")]],
    ]
    table_area = F("知识单元列表区", [
        F("列表标题行", [T("知识单元列表", 15, "#222222", "600", fill_w=False),
                         T("编号、标题、来源资料、分类、版本、发布状态（行内附 import_job 轻提示）、更新时间、chunk_id 占位、操作（查看 / 发布 / 下架）。", 12, "#777777")],
          width="fill_container", justify="space_between", align="center"),
        table(cols, rows, widths, row_h=56),
        F("分页区", [
            T("共 5 条", 12, "#777777", fill_w=False),
            F("分页按钮", [btn("上一页"), btn("1", primary=True), btn("下一页")], gap=6, align="center"),
        ], width="fill_container", justify="space_between", align="center"),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FFFFFF",
        stroke=S("#D9D9D9"), corner=4)

    states = F("状态与操作反馈示例", [
        section_title("状态流转与操作反馈示例"),
        F("状态并排", [
            state_box("发布动作（待发布 → 已发布）", [
                "点击 [发布]：只投递索引任务（import_job 类型=index），知识单元保持“待发布”、chunk_id 为空。",
                "Worker 写入 Milvus 成功后：状态置为“已发布”，生成 chunk_id，记录 published_at。",
                "写入失败：保持“待发布”，记录错误原因，可重新点击 [发布] 重试。",
            ]),
            state_box("下架动作（已发布 → 已下架）", [
                "点击 [下架] → 二次确认弹层。",
                "确认后状态置为“已下架”，保留记录；删除 Milvus 向量并清理缓存。",
                "用户端不再检索与引用。",
            ]),
            state_box("空态 / 错误态", [
                "空态：暂无符合条件的知识单元，可调整筛选条件。",
                "加载态：列表骨架占位。",
                "错误态：加载失败，提供 [重试]。",
            ]),
        ], width="fill_container", gap=12, align="top"),
    ], width="fill_container", vertical=True, gap=10)

    note = page_footer_note("页面标注（评审说明，非界面元素）", [
        "页面名称：知识单元列表页；路径建议 /admin/units。",
        "筛选：来源资料（选项来源：资料列表）、分类、发布状态、关键词（标题/内容）。",
        "列表字段：编号、标题、来源资料、分类、版本、发布状态、更新时间、chunk_id 占位、操作。",
        "发布状态行内附 import_job 轻提示（待执行 / 执行中 / 成功 / 失败（可重试）），仅提示任务进度，不是知识单元状态。",
        "状态枚举只用：待发布 / 已发布 / 已下架。",
        "操作：待发布 → [发布][查看]；已发布 → [下架][查看]；已下架 → [查看]。",
        "[查看] → 知识单元详情页；[发布]/[下架] 按原型中反馈规则处理（见状态示例）。",
        "本页不提供新增、编辑、删除按钮。",
    ])
    body = [
        filter_block, table_area, states, note,
    ]
    return admin_page("知识单元列表页", "知识单元", "知识单元 / 知识单元列表",
                      "知识单元列表", [T("状态枚举：待发布 / 已发布 / 已下架", 12, "#777777", fill_w=False)], body,
                      status_bar=bottom_note("跳转：知识单元列表页 →[查看] 知识单元详情页；→来源资料列名称可点击 → 资料详情页；→[发布]/[下架] 仅更新状态（不跳页）；→左侧菜单 [资料管理] 资料列表页。"))


# =====================================================================
# 页面 5：知识单元详情页
# =====================================================================
def page_unit_detail():
    kv_fields = [("编号", "KU-0001"), ("标题", "浦东机场到市区交通"),
                 ("分类", "交通（transport）"), ("发布状态", "待发布"),
                 ("来源资料", "上海交通指南（点击跳转资料详情页）"), ("来源版本", "v1"),
                 ("来源资料ID", "mat_0001"), ("来源 Section", "section_id：sec_0001（标题路径：上海交通指南 › 机场交通 › 浦东机场）"),
                 ("原文定位信息", "标题路径 + 行号：第 3 行（PDF 可选时记录页码）"), ("单元 ID", "unit_0001"),
                 ("chunk_id", "—（待发布为空；发布并写入索引成功后生成）"), ("发布时间 published_at", "—（发布成功后记录）"),
                 ("更新时间", "2026-12-21 10:05")]
    kv_rows = []
    for i in range(0, len(kv_fields), 2):
        pair = kv_fields[i:i + 2]
        cells = []
        for k, v in pair:
            cells.append(T(k, 13, "#777777", fill_w=False, width=130))
            cells.append(T(v, 13, "#222222"))
        while len(cells) < 4:
            cells.append(F("占位", [], width="fill_container"))
        # 字段行横向排列：字段值文本为 fill_container，字段行自身需补 width="fill_container"
        kv_rows.append(F("字段行" + str(i // 2 + 1), cells, width="fill_container", gap=10, align="center"))
    base_card = F("知识单元基本信息区", [
        section_title("基本信息", "字段来自 KnowledgeUnit；状态枚举只用：待发布 / 已发布 / 已下架。"),
        F("基本信息网格", kv_rows, width="fill_container", vertical=True, gap=10),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FFFFFF",
        stroke=S("#D9D9D9"), corner=4)

    content_card = F("知识内容区（只读）", [
        section_title("知识单元内容（只读）", "内容必须与来源资料一致；用于回答引用来源展示。"),
        F("内容正文框", [
            T("从浦东机场前往市区，可乘坐地铁 2 号线（浦东国际机场站 → 南京东路站，约 70 分钟）；", 13, "#333333"),
            T("也可乘坐机场大巴前往市区……（此处显示知识单元 content 正文，只读，不提供编辑入口）", 13, "#555555"),
        ], width="fill_container", vertical=True, gap=8, padding=[14, 16], fill="#FAFAFA",
            stroke=S("#BDBDBD"), corner=3),
        T("原文定位信息用于用户端“引用来源”展示：资料名称、知识单元标题、原文定位（标题路径 / 章节 / 行号 / 页码）。", 12, "#777777"),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FFFFFF",
        stroke=S("#D9D9D9"), corner=4)

    source_card = F("来源资料与定位区", [
        section_title("来源资料与原文定位", "每个知识单元必须保留来源资料与原文定位信息。"),
        F("来源行", [
            T("来源资料：上海交通指南（点击跳转资料详情页）", 13, "#333333", fill_w=False),
            T("｜ 来源 Section：sec_0001", 13, "#333333", fill_w=False),
            T("｜ 定位：上海交通指南 › 机场交通 › 浦东机场 › 第 3 行", 13, "#333333", fill_w=False),
        ], gap=8, align="center"),
        T("来源资料或原文定位信息为引用来源展示依据；不可为空（由资料解析生成）。", 12, "#777777"),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FAFAFA",
        stroke=S("#D9D9D9"), corner=4)

    action_card = F("状态示例区（非按钮，仅说明）", [
        section_title("状态与操作（三种状态示例，按当前状态只显示一种）"),
        F("状态示例-待发布（当前）", [
            tag("待发布", "wait"),
            T("当前状态，页头只显示：[发布] 按钮（即上方页头按钮）。", 12, "#777777", fill_w=False),
        ], gap=10, align="center"),
        F("状态示例-已发布", [
            tag("已发布", "ok"),
            T("已发布时，页头只显示：[下架] 按钮（替换 [发布]）。", 12, "#777777", fill_w=False),
        ], gap=10, align="center"),
        F("状态示例-已下架", [
            tag("已下架", "off"),
            T("已下架时：无发布/下架按钮（只有返回知识单元列表入口，位于页头）。", 12, "#777777", fill_w=False),
        ], gap=10, align="center"),
        T("点击 [发布] 只投递索引任务，知识单元保持“待发布”，Worker 写入 Milvus 成功后才置“已发布”、生成 chunk_id、记录 published_at；失败保持待发布并记录错误，可重试。", 12, "#777777"),
        T("点击 [下架] → 二次确认 → 置“已下架”，保留记录，用户端不再检索与引用。", 12, "#777777"),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FFFFFF",
        stroke=S("#D9D9D9"), corner=4)

    note = page_footer_note("页面标注（评审说明，非界面元素）", [
        "页面名称：知识单元详情页；路径建议 /admin/units/:id。",
        "基本信息字段：编号、标题、分类、发布状态、来源资料、来源版本、来源资料ID、来源 Section、原文定位信息、单元 ID、chunk_id、发布时间 published_at、更新时间。",
        "知识单元内容只读；不提供编辑、删除入口。",
        "页头操作区只有一套按钮：待发布 → 返回知识单元列表 + [发布]；已发布 → 返回知识单元列表 + [下架]；已下架 → 返回知识单元列表（无发布/下架按钮）。不同时出现发布与下架。",
        "[发布] 规则：只投递索引任务，保持“待发布”、chunk_id 为空；索引写入成功后才置“已发布”并生成 chunk_id、published_at；失败保持待发布可重试。",
        "[下架]：二次确认后置“已下架”，保留记录，删除向量并清缓存。",
        "状态枚举仅：待发布 / 已发布 / 已下架。",
    ])
    body = [
        base_card, content_card, source_card, action_card, note,
    ]
    return admin_page("知识单元详情页", "知识单元", "知识单元 / 知识单元详情",
                      "知识单元详情", [btn("← 返回知识单元列表"), btn("发布", primary=True)], body,
                      status_bar=bottom_note("跳转：知识单元详情页 →[来源资料] 资料详情页；→[发布]/[下架] 留在当前页更新状态；→[返回知识单元列表] 知识单元列表页。"),
                      breadcrumb_right=T("当前状态：待发布", 12, "#777777", fill_w=False))


# =====================================================================
# 页面 6：知识库首页 / 问答页
# =====================================================================
def page_user_home():
    header = F("顶部导航", [
        T("旅游知识库", 20, "#222222", "600", fill_w=False),
        T("单轮问答 ｜ 无需登录 ｜ 依据已发布资料作答并展示引用来源", 12, "#777777", fill_w=False),
    ], width="fill_container", justify="space_between", align="center", padding=[12, 24],
        fill="#FFFFFF", stroke=S("#D9D9D9", side="bottom"))

    hero = F("提问入口区", [
        T("向旅游知识库提问", 24, "#222222", "600", align="center"),
        T("覆盖交通、景点、线路、美食、酒店五类已发布旅游资料；回答会展示引用来源，资料不足会明确提示。", 13, "#666666", align="center"),
        F("提问输入行", [
            F("问题输入框", [T("请输入你的旅游问题，例如：浦东机场怎么去外滩？", 14, "#888888")], width=620,
              height=44, padding=[0, 14], align="center", fill="#FFFFFF", stroke=S("#9A9A9A"), corner=4),
            btn("提交问题", primary=True),
        ], gap=10, align="center", justify="center"),
        T("每次提问为独立的单轮问答，不保留历史会话；无需注册登录。", 12, "#777777", align="center"),
    ], width="fill_container", vertical=True, gap=10, padding=[26, 24], fill="#FAFAFA",
        stroke=S("#D9D9D9"), corner=6, align="center")

    scope_cards = []
    scopes = [("交通", "交通方式、线路与换乘说明"), ("景点", "景点介绍、开放时间与游玩看点"),
              ("线路", "多日游线路与行程安排"), ("美食", "特色美食与推荐说明"), ("酒店", "住宿区域与酒店选择说明")]
    for name, desc in scopes:
        scope_cards.append(F("范围-" + name, [tag(name, "ok"), T(desc, 12, "#555555")],
                             width="fill_container", vertical=True, gap=8, padding=[12, 12],
                             fill="#FFFFFF", stroke=S("#D9D9D9"), corner=4))
    scope = F("五类知识范围说明区", [
        section_title("知识范围（五类固定，无子分类）"),
        F("五类范围卡片", scope_cards, width="fill_container", gap=10),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FFFFFF",
        stroke=S("#D9D9D9"), corner=4)

    examples = F("示例问题区", [
        section_title("示例问题", "前端静态配置；点击示例问题可填入输入框并提交。"),
        F("示例行1", [tag("浦东机场到市区有哪些交通方式？"), tag("西湖的开放时间和游玩看点是什么？"), tag("成都三日游线路怎么安排？")], gap=8, align="center"),
        F("示例行2", [tag("成都有哪些特色美食？"), tag("西湖周边酒店怎么选？")], gap=8, align="center"),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FFFFFF",
        stroke=S("#D9D9D9"), corner=4)

    boundary = F("回答边界提示", [
        T("回答边界", 13, "#333333", "600", fill_w=False),
        T("仅依据知识库已发布资料作答，不编造资料中不存在的事实、数字、政策与结论。知识库不包含实时票价、实时余票、预订下单、地图导航等信息。", 12, "#555555"),
    ], width="fill_container", vertical=True, gap=6, padding=[12, 16], fill="#FAFAFA",
        stroke=S("#CCCCCC"), corner=4)

    note = page_footer_note("页面标注（评审说明，非界面元素）", [
        "页面名称：知识库首页 / 问答页（提问入口）；用户端页面，无需登录。",
        "区块：问题输入框、提交按钮、五类知识范围说明、示例问题、回答边界提示。",
        "[提交问题] 或点击示例问题 → 智能问答页（结果页），发起单轮提问。",
        "首页仅展示已发布知识支持的范围说明；示例问题需与当前已发布知识内容相符。",
        "不提供历史会话、个人中心、登录入口。",
    ])
    root = F("知识库首页-问答页", [
        header,
        F("页面主体", [hero, scope, examples, boundary, note], width="fill_container",
          vertical=True, gap=14, padding=[18, 24], fill="#F7F7F7"),
    ], width=1280, height=1400, vertical=True, fill="#F7F7F7", clip=True)
    return root


# =====================================================================
# 页面 7：智能问答页（结果页）
# =====================================================================
def page_user_result():
    header = F("顶部导航", [
        T("旅游知识库", 20, "#222222", "600", fill_w=False),
        T("单轮问答 ｜ 无需登录 ｜ 回答仅依据已发布资料", 12, "#777777", fill_w=False),
    ], width="fill_container", justify="space_between", align="center", padding=[12, 24],
        fill="#FFFFFF", stroke=S("#D9D9D9", side="bottom"))

    ask_bar = F("重新提问入口区", [
        F("问题输入框", [T("继续提问：请输入新的问题……", 14, "#888888")], width=620, height=42,
          padding=[0, 14], align="center", fill="#FFFFFF", stroke=S("#9A9A9A"), corner=4),
        btn("重新提问", primary=True),
        T("每次提问独立处理，不读取上一轮上下文", 12, "#777777", fill_w=False),
    ], width="fill_container", gap=10, align="center", padding=[12, 16], fill="#FAFAFA",
        stroke=S("#D9D9D9"), corner=4)

    q_bubble = F("用户问题气泡", [
        T("用户问题", 12, "#888888", fill_w=False),
        T("浦东机场怎么去外滩？", 15, "#222222", "600"),
    ], width=760, vertical=True, gap=4, padding=[10, 14], fill="#EFEFEF",
        stroke=S("#C9C9C9"), corner=4)

    answer_card = F("答案区", [
        section_title("回答（流式逐步展示）", "回答以流式方式逐步展示；每句结论后用 [n] 标注引用编号。"),
        F("回答正文框", [
            T("从浦东机场到外滩可乘坐地铁 2 号线至南京东路站，步行约 10 分钟到达外滩 [1]。也可乘坐机场大巴前往市区，再换乘公共交通到达外滩 [2]。", 14, "#222222", lh=1.6),
            T("（流式输出占位：生成过程中逐字追加；完成后展示引用来源区）", 12, "#999999"),
        ], width="fill_container", vertical=True, gap=8, padding=[14, 16], fill="#FFFFFF",
            stroke=S("#9A9A9A"), corner=4),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FFFFFF",
        stroke=S("#D9D9D9"), corner=4)

    cite1 = F("引用卡片[1]", [
        F("卡片标题行", [T("[1]", 15, "#222222", "600", fill_w=False),
                         T("资料名称：上海交通指南", 13, "#333333", "600", fill_w=False),
                         btn("查看原文")], gap=12, align="center"),
        T("知识单元标题：浦东机场到市区交通", 13, "#333333"),
        T("原文定位信息：上海交通指南 › 机场交通 › 浦东机场 › 第 3 行", 13, "#555555"),
    ], width="fill_container", vertical=True, gap=6, padding=[12, 14], fill="#FAFAFA",
        stroke=S("#BDBDBD"), corner=4)
    cite2 = F("引用卡片[2]", [
        F("卡片标题行", [T("[2]", 15, "#222222", "600", fill_w=False),
                         T("资料名称：上海交通指南", 13, "#333333", "600", fill_w=False),
                         btn("查看原文")], gap=12, align="center"),
        T("知识单元标题：机场大巴线路", 13, "#333333"),
        T("原文定位信息：上海交通指南 › 机场交通 › 机场大巴 › 第 12 行", 13, "#555555"),
    ], width="fill_container", vertical=True, gap=6, padding=[12, 14], fill="#FAFAFA",
        stroke=S("#BDBDBD"), corner=4)
    cite_area = F("引用来源区（PRD 5.2.3）", [
        section_title("引用来源", "按 PRD 5.2.3：至少包含资料名称、知识单元标题、原文定位信息；点击 [查看原文] 打开原文查看弹层。"),
        cite1, cite2,
        T("引用来源必须与实际用于回答的知识单元一致，不得标注未使用的资料；引用编号 [1][2] 与回答正文标注一一对应。", 12, "#777777"),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FFFFFF",
        stroke=S("#D9D9D9"), corner=4)

    modal = F("原文查看弹层（点击 [查看原文] 打开）", [
        F("弹层标题行", [T("原文查看 · [1] 浦东机场到市区交通", 14, "#222222", "600", fill_w=False), btn("关闭")],
          width="fill_container", justify="space_between", align="center"),
        T("资料名称：上海交通指南　｜　知识单元标题：浦东机场到市区交通", 12, "#777777"),
        F("原文片段框", [
            T("从浦东机场前往市区，可乘坐地铁 2 号线（浦东国际机场站 → 南京东路站，约 70 分钟）……", 13, "#333333"),
            T("（此处展示引用来源对应的原文片段与定位信息；关闭弹层返回问答结果）", 12, "#999999"),
        ], width="fill_container", vertical=True, gap=6, padding=[12, 14], fill="#FFFFFF",
            stroke=S("#9A9A9A"), corner=3),
    ], width="fill_container", vertical=True, gap=8, padding=[14, 16], fill="#F2F2F2",
        stroke=S("#888888", thickness=1), corner=4)

    msg_area = F("提示消息区（PRD 5.2.4）", [
        section_title("提示消息（拒答 / 资料不足）", "按 PRD 5.2.4：说明缺少哪些信息或资料存在哪些不一致；不展示引用来源卡片。"),
        T("说明：以下三种提示为互斥状态示例（同一时刻只会出现一种）；出现任一提示时属于拒答场景，页面不展示上方引用来源区。", 12, "#AA4444"),
        F("提示-资料不足", [
            T("资料不足提示", 13, "#333333", "600", fill_w=False),
            T("未在知识库中找到相关资料。缺少信息：（占位）请补充具体信息或换个问法。", 13, "#555555"),
            T("（文案遵循 PRD 5.2.4：明确说明缺少哪些信息，可给出下一步补充方向）", 12, "#888888"),
        ], width="fill_container", vertical=True, gap=6, padding=[12, 14], fill="#FAFAFA",
            stroke=S("#BDBDBD"), corner=4),
        F("提示-超出范围", [
            T("超出知识库范围提示", 13, "#333333", "600", fill_w=False),
            T("知识库不包含实时票价、实时余票、预订下单、地图导航等信息。", 13, "#555555"),
        ], width="fill_container", vertical=True, gap=6, padding=[12, 14], fill="#FAFAFA",
            stroke=S("#BDBDBD"), corner=4),
        F("提示-资料冲突", [
            T("资料冲突提示", 13, "#333333", "600", fill_w=False),
            T("找到的资料存在不一致：（占位）不同说法 / 无法确定，系统不自行编造结论。", 13, "#555555"),
        ], width="fill_container", vertical=True, gap=6, padding=[12, 14], fill="#FAFAFA",
            stroke=S("#BDBDBD"), corner=4),
        T("（拒答时写入 MissedQuestion，后台无管理页面）", 12, "#888888"),
    ], width="fill_container", vertical=True, gap=10, padding=[14, 16], fill="#FFFFFF",
        stroke=S("#D9D9D9"), corner=4)

    note = page_footer_note("页面标注（评审说明，非界面元素）", [
        "页面名称：智能问答页（结果页）；用户端页面；引用来源区与提示消息区均为本页区块，不单独成页。",
        "区块：用户问题气泡、答案区（流式展示，正文带 [n] 引用编号）、引用来源区（资料名称、知识单元标题、原文定位信息、[查看原文] 弹层）、提示消息区（按 PRD 5.2.4）、重新提问入口。",
        "引用来源区按 PRD 5.2.3 画；引用展示细节（如行内/卡片/弹层形式）PRD 9.2 第 14 条待确认，当前按“行内编号 + 引用卡片 + 原文弹层”占位。",
        "提示消息按 PRD 5.2.4 画：资料不足提示说明缺少哪些信息，超出范围/资料冲突另有提示；三种提示为互斥状态示例，拒答时不展示引用来源卡片。",
        "按钮：[查看原文] 打开原文查看弹层；[关闭] 关闭弹层；[重新提问]（顶部输入行，唯一一处）发起新的单轮问题。",
        "PRD 5.2.2“停止/重新生成入口（是否需要待确认）”未画，待确认后再补。",
        "每次提问独立处理，不读取上一轮上下文；问答记录后台自动落库（管理端无问答记录页）。",
        "不提供登录、历史会话、点赞/点踩、复制引用等范围外按钮。",
    ])
    main = F("页面主体", [ask_bar, q_bubble, answer_card, cite_area, modal, msg_area, note],
             width="fill_container", vertical=True, gap=14, padding=[18, 24], fill="#F7F7F7")
    root = F("智能问答页-结果页", [header, main], width=1280, height=2200, vertical=True,
             fill="#F7F7F7", clip=True)
    return root


# =====================================================================
# 输出
# =====================================================================
def save(path, frame):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    doc = {"version": "2.11", "children": [frame]}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    print("saved", path)


def main():
    base = r"e:\code\1组-鲍晓斌-知识库-旅游\2_原型图"
    admin_dir = os.path.join(base, "后台管理页面")
    user_dir = os.path.join(base, "用户端")
    save(os.path.join(admin_dir, "01-旅游资料列表页.pen"), page_material_list())
    save(os.path.join(admin_dir, "02-资料上传页.pen"), page_material_upload())
    save(os.path.join(admin_dir, "03-资料详情页.pen"), page_material_detail())
    save(os.path.join(admin_dir, "04-知识单元列表页.pen"), page_unit_list())
    save(os.path.join(admin_dir, "05-知识单元详情页.pen"), page_unit_detail())
    save(os.path.join(user_dir, "06-知识库首页-问答页.pen"), page_user_home())
    save(os.path.join(user_dir, "07-智能问答页-结果页.pen"), page_user_result())


if __name__ == "__main__":
    main()

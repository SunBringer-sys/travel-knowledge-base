# -*- coding: utf-8 -*-
"""旅游知识库原型 .pen 布局自检脚本。

检查 7 个 .pen 文件中是否存在布局宽度问题，命中规则：
  R1 横向 frame 没设 width，却有 fill_container 子文本
  R2 竖向 frame 没设 width，却有 fill_container 子文本
  R3 文本节点宽度 < 30
  R4 子节点超出父框或画板边界（按固定宽度估算）
  R5 空文本（content 为空或纯空白）
  R6 重复 id
  R7 frame 没设 width 且直接子节点里有 ≥2 个 width=fill_container 的节点
     （无宽父框里的 fill 子节点会被压成 0 宽，导致卡片竖排）

用法：
  python _check_pen.py            # 只检查并打印 + 写报告
  python _check_pen.py --json     # 额外输出 JSON 统计
"""

import glob
import json
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))

# 7 个原型文件（与 _gen_pen.py 输出一致）
PEN_FILES = [
    os.path.join(BASE, "后台管理页面", "01-旅游资料列表页.pen"),
    os.path.join(BASE, "后台管理页面", "02-资料上传页.pen"),
    os.path.join(BASE, "后台管理页面", "03-资料详情页.pen"),
    os.path.join(BASE, "后台管理页面", "04-知识单元列表页.pen"),
    os.path.join(BASE, "后台管理页面", "05-知识单元详情页.pen"),
    os.path.join(BASE, "用户端", "06-知识库首页-问答页.pen"),
    os.path.join(BASE, "用户端", "07-智能问答页-结果页.pen"),
]


def _get_padding(pad):
    """把 padding 属性规范化为 (垂直, 水平) 二元组。"""
    if pad is None:
        return 0, 0
    if isinstance(pad, (int, float)):
        return pad, pad
    if isinstance(pad, list):
        if len(pad) == 1:
            return pad[0], pad[0]
        if len(pad) == 2:
            # 样例里的写法是 [垂直, 水平]
            return pad[0], pad[1]
        if len(pad) == 4:
            return pad[0], pad[2]
    return 0, 0


def _is_num(v):
    """判断宽度是否为数字。"""
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_fill(v):
    """判断宽度是否为 fill_container。"""
    return v == "fill_container"


def _resolve_width(node, parent_avail):
    """在已知父可用宽度的情况下，计算节点可用宽度。

    返回 (avail, kind)：kind = 'num' 表示固定宽度，'fill' 表示填充父宽，
    'none' 表示宽度缺失（由内容撑开）。
    """
    w = node.get("width")
    if _is_num(w):
        return w, "num"
    if _is_fill(w):
        return parent_avail, "fill"
    return None, "none"


def check_file(path):
    """检查单个 .pen 文件，返回命中的问题列表。"""
    hits = []
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    name = os.path.basename(path)

    # R6 重复 id：遍历时统计
    seen_ids = {}

    def add(rule, node_path, detail):
        hits.append((name, rule, node_path, detail))

    def walk(node, parent_path):
        """递归遍历节点，检查各类规则。"""
        # 文本节点单独排查
        if node.get("type") == "text":
            nid = node.get("id")
            if nid is not None:
                if nid in seen_ids:
                    add("R6", parent_path, "重复 id=%s" % nid)
                seen_ids[nid] = parent_path
            content = node.get("content", "")
            # R5 空文本
            if isinstance(content, str) and content.strip() == "":
                add("R5", parent_path, "空文本 name=%s" % node.get("name"))
            # R3 文本节点宽度 < 30
            w = node.get("width")
            if _is_num(w) and w < 30:
                add("R3", parent_path, "文本宽度 %s < 30 name=%s content=%r" % (w, node.get("name"), content[:20]))
            return

        if node.get("type") != "frame":
            # 其他类型不参与本检查
            nid = node.get("id")
            if nid is not None:
                if nid in seen_ids:
                    add("R6", parent_path, "重复 id=%s" % nid)
                seen_ids[nid] = parent_path
            for c in node.get("children", []) or []:
                walk(c, parent_path + "/" + str(node.get("name", "")))
            return

        nid = node.get("id")
        if nid is not None:
            if nid in seen_ids:
                add("R6", parent_path, "重复 id=%s" % nid)
            seen_ids[nid] = parent_path

        npath = parent_path + "/" + str(node.get("name", "?"))
        width = node.get("width")
        layout = node.get("layout", "horizontal")
        children = node.get("children", []) or []

        # R1/R2：当前 frame 没设 width，直接子文本带 fill_container
        if width is None:
            has_fill_text = False
            for c in children:
                if c.get("type") == "text" and _is_fill(c.get("width")):
                    has_fill_text = True
                    break
            if has_fill_text:
                rule = "R2" if layout == "vertical" else "R1"
                add(rule, npath, "frame 未设 width，存在 fill_container 子文本")

            # R7：frame 未设 width，且直接子节点中 fill_container 的节点 ≥ 2 个
            # （无宽父框无法给 fill 子节点分配宽度，多个卡片会被压成 0 宽竖排）
            fill_child_count = sum(1 for c in children if _is_fill(c.get("width")))
            if fill_child_count >= 2:
                add("R7", npath, "frame 未设 width，存在 %d 个 fill_container 直接子节点" % fill_child_count)

        # 继续向下遍历
        for c in children:
            walk(c, npath)

    root = doc.get("children", [])[0] if doc.get("children") else None
    if root is None:
        add("R4", "/", "文件没有根 frame")
        return hits

    # 先做全树遍历（R1/R2/R3/R5/R6）
    walk(root, "")

    # R4 溢出检查：先用 fill 传播推导每个节点的可用宽度
    def check_overflow(node, parent_avail, path):
        """估算节点尺寸是否超出父框可用宽度。"""
        npath = path + "/" + str(node.get("name", "?"))
        if node.get("type") != "frame":
            # 文本固定宽度超出父可用宽
            w = node.get("width")
            if _is_num(w) and parent_avail is not None and w > parent_avail:
                add("R4", npath, "文本宽 %s > 父可用宽 %s" % (w, parent_avail))
            return
        layout = node.get("layout", "horizontal")
        pad_v, pad_h = _get_padding(node.get("padding"))
        width = node.get("width")

        # 计算本节点可用宽度
        if _is_num(width):
            my_avail = width
        elif _is_fill(width):
            my_avail = parent_avail
        else:
            my_avail = parent_avail  # 缺省按父宽

        children = node.get("children", []) or []
        if my_avail is None:
            for c in children:
                check_overflow(c, None, npath)
            return

        inner = my_avail - pad_h * 2
        if inner < 0:
            inner = 0

        if layout == "vertical":
            # 竖向：每个固定宽子项不能超 inner；fill 子项按 inner 传下去
            for c in children:
                cw = c.get("width")
                if _is_num(cw) and cw > inner:
                    add("R4", npath + "/" + str(c.get("name", "?")),
                        "子节点固定宽 %s > 父可用宽 %s" % (cw, inner))
                check_overflow(c, inner, npath)
        elif layout == "none":
            # 绝对定位，用 x+width 判断
            for c in children:
                cw = c.get("width")
                cx = c.get("x", 0) or 0
                if _is_num(cw) and cx + cw > inner:
                    add("R4", npath + "/" + str(c.get("name", "?")),
                        "绝对定位子节点 x+w=%s+%s > 父可用宽 %s" % (cx, cw, inner))
                check_overflow(c, inner, npath)
        else:
            # 横向：固定宽子项之和 + gap + padding 不能超 inner
            gap = node.get("gap", 0) or 0
            fixed_sum = 0
            fill_count = 0
            for c in children:
                cw = c.get("width")
                if _is_num(cw):
                    fixed_sum += cw
                elif _is_fill(cw):
                    fill_count += 1
                # 未设 width 的文本按 0 估算（内容撑开，不可精确算）
            if fixed_sum + gap * max(0, len(children) - 1) > inner and fill_count == 0:
                add("R4", npath, "横向固定宽合计 %s + gap %s > 父可用宽 %s"
                    % (fixed_sum, gap * max(0, len(children) - 1), inner))
            # 子项 fill 时平分，传给子帧；否则 inner 传给子帧
            for c in children:
                cw = c.get("width")
                if _is_fill(cw):
                    child_avail = (inner - fixed_sum - gap * max(0, len(children) - 1)) // max(1, fill_count)
                else:
                    child_avail = inner
                check_overflow(c, child_avail, npath)

    check_overflow(root, None, "")

    return hits


def main():
    """主入口：扫描 7 个 .pen 文件，输出命中清单。"""
    all_hits = []
    for p in PEN_FILES:
        if not os.path.exists(p):
            print("MISSING:", p)
            continue
        all_hits.extend(check_file(p))

    # 按文件分组打印
    by_file = {}
    for h in all_hits:
        by_file.setdefault(h[0], []).append(h)

    for p in PEN_FILES:
        name = os.path.basename(p)
        hs = by_file.get(name, [])
        print("== %s : %d 命中" % (name, len(hs)))
        for _, rule, npath, detail in hs:
            print("   [%s] %s :: %s" % (rule, npath, detail))

    # 写报告（每次覆盖）
    report_path = os.path.join(BASE, "_pen_check_report.txt")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write("旅游知识库原型 .pen 布局自检报告\n")
        f.write("总命中: %d\n\n" % len(all_hits))
        for name in [os.path.basename(p) for p in PEN_FILES]:
            hs = by_file.get(name, [])
            f.write("== %s : %d 命中\n" % (name, len(hs)))
            for _, rule, npath, detail in hs:
                f.write("   [%s] %s :: %s\n" % (rule, npath, detail))
            f.write("\n")
    print("\n报告已写: %s" % report_path)
    print("总命中: %d" % len(all_hits))

    if "--json" in sys.argv:
        print(json.dumps({
            "total": len(all_hits),
            "by_file": {k: len(v) for k, v in by_file.items()},
        }, ensure_ascii=False))

    return 0 if len(all_hits) == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

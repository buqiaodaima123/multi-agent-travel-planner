"""将已展示的行程快照排版为 PDF 或 PNG，不访问模型、地图或外部图片服务。"""

from functools import lru_cache
from io import BytesIO
from pathlib import Path
import os
import re

from PIL import Image, ImageDraw, ImageFont
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from app.errors import AppError

WIDTH, PAGE_HEIGHT, MARGIN = 595, 842, 38
INK, MUTED, GREEN, LINE = "#304739", "#7b887d", "#50734d", "#e1e8dc"


@lru_cache(maxsize=1)
def export_font():
    """使用部署机器的中文字体，并嵌入 PDF；不依赖阅读者安装字体。"""
    candidates = [Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc",
                  Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/simsun.ttc",
                  Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
                  Path("/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf")]
    for path in candidates:
        if path.is_file():
            try:
                pdfmetrics.registerFont(TTFont("TravelExport", str(path), subfontIndex=0))
                return str(path)
            except Exception:
                continue
    raise AppError("导出需要中文字体，请在服务机器安装微软雅黑、宋体或文泉驿微米黑", code="export_font_unavailable", status_code=503)


def money(amount):
    """导出金额沿用全组人民币口径，空值不能显示为零。"""
    return "待核实" if amount is None else f"¥{amount:,.0f}"


def wrap(text, size, width):
    """按实际内嵌字体宽度折行，保留中文和用户明确的换行。"""
    lines = []
    for paragraph in str(text or "").splitlines() or [""]:
        line = ""
        for char in paragraph:
            if line and pdfmetrics.stringWidth(line + char, "TravelExport", size) > width:
                lines.append(line)
                line = ""
            line += char
        lines.append(line)
    return lines


def content_blocks(req, version, offline):
    """两种格式共用完整行程、费用和提醒；不导出聊天、工具日志或私人原文。"""
    blocks = []
    usable = WIDTH - MARGIN * 2

    def text_block(text, size=11, color=INK, gap=10, indent=0, background=None, keep_next=0):
        """普通段落折行，标题与随后的内容一起分页。"""
        lines = wrap(text, size, usable - indent - (24 if background else 0))
        blocks.append({"height": len(lines) * (size * 1.55) + gap + (20 if background else 0),
                       "lines": lines, "size": size, "color": color, "indent": indent, "background": background,
                       "keep_next": keep_next})

    text_block("行间  /  旅行行程", 11, GREEN, 15)
    text_block(f"{req.destination_city} · {req.days}日行程", 26, GREEN, 12)
    text_block(f"{req.origin_city} → {req.destination_city}    {req.start_date} 至 {req.end_date}", 11, MUTED, 7)
    text_block(f"{req.group_size}人同行 · 第{version.version_number}版 · 导出后仍可继续修改", 10, MUTED, 18)
    if offline:
        text_block("离线演示：交通、天气与景点信息来自固定样例，不代表真实查询或可购报价。", 10, "#9a7845", 12, background="#faf3e6")
    budget = version.budget
    text_block("费用概览", 17, GREEN, 12)
    range_text = (f"{money(budget.estimate_low)} - {money(budget.estimate_high)}"
                  if budget.estimate_low is not None else money(budget.total))
    text_block(("费用参考：" if budget.complete else "已计入部分：") + range_text, 18, GREEN, 9)
    text_block(f"点估算 {money(budget.total)} · 人均 {money(budget.per_person_total)}" +
               (f" · 全组预算上限 {money(budget.limit)}" if budget.limit is not None else " · 未设置预算上限"), 10, MUTED, 13)
    for label, amount in (("去程交通", budget.transport_outbound), ("返程交通", budget.transport_return),
                          ("住宿", budget.accommodation), ("餐饮", budget.meals), ("门票与活动", budget.tickets),
                          ("当地交通", budget.local_transport), ("其他", budget.other)):
        blocks.append({"height": 26, "row": (label, money(amount))})
    if not budget.complete:
        text_block("尚有费用缺项：" + "；".join(budget.incomplete_reasons), 10, "#9a7845", 15, background="#faf3e6")
    for day in version.days:
        title = re.sub(r"^第\s*\d+\s*天\s*[:：·-]?\s*", "", day.title)
        text_block(f"第{day.day_index + 1}天 · {day.date}    {title}", 16, GREEN, 11, background="#eef4e8", keep_next=2)
        text_block("交通日：不安排目的地游玩，交通按实际日期列出" if day.window_start >= day.window_end else f"当地游玩时间 {day.window_start:%H:%M} - {day.window_end:%H:%M}；往返交通另列如下", 10, MUTED, 13)
        for item in day.items:
            lines = []
            for text, size, color in ((f"{item.start:%H:%M} - {item.end:%H:%M}   {item.title}", 12, INK),
                                      ((item.location.name if item.location else ""), 10, MUTED),
                                      (item.cost_note, 10, MUTED), (item.notes, 10, MUTED)):
                if text:
                    lines.extend((line, size, color) for line in wrap(text, size, usable - 24))
            if item.cost:
                lines.append(("本项全组费用 " + money(item.cost), 10, GREEN))
            blocks.append({"height": sum(size * 1.6 for _, size, _ in lines) + 24, "activity": lines})
    text_block("费用与出行提醒", 17, GREEN, 12, keep_next=1)
    for note in budget.assumptions:
        text_block(note, 10, MUTED, 10)
    for issue in version.issues:
        if issue.severity.value in {"error", "warning"}:
            text_block("提醒：" + issue.message, 10, "#9a7845", 10)
    text_block("这是当前行程的离线快照。估算不等于报价，行程不代表已订票或已完成预约；出发前请再次核对票价、开放时间和预约要求。", 10, MUTED, 12)
    return blocks


def layout(blocks, paginated):
    """产生共用绘图指令；PDF 自动分页，PNG 按同一内容生成连续长图。"""
    # 极长备注可跨页，普通活动仍作为一个整体排版。
    expanded = []
    for block in blocks:
        if paginated and block["height"] > PAGE_HEIGHT - MARGIN - 45:
            key = "activity" if "activity" in block else "lines"
            chunk, height = [], 24
            for line in block[key]:
                line_height = line[1] * 1.6 if key == "activity" else block["size"] * 1.55
                if chunk and height + line_height > PAGE_HEIGHT - MARGIN - 45:
                    expanded.append({**block, key: chunk, "height": height, "keep_next": 0})
                    chunk, height = [], 24
                chunk.append(line)
                height += line_height
            if chunk:
                expanded.append({**block, key: chunk, "height": height, "keep_next": 0})
        else:
            expanded.append(block)
    pages, operations, y = [], [], MARGIN
    for index, block in enumerate(expanded):
        height = block["height"]
        together = height + sum(b["height"] for b in expanded[index + 1:index + 1 + block.get("keep_next", 0)])
        if paginated and y + together > PAGE_HEIGHT - 45 and operations:
            pages.append(operations)
            operations, y = [], MARGIN
        if block.get("background"):
            operations.append(("rect", MARGIN, y, WIDTH - 2 * MARGIN, height - 7, block["background"]))
        if "row" in block:
            label, value = block["row"]
            operations.extend([("text", MARGIN + 8, y, label, 11, MUTED),
                               ("text", WIDTH - MARGIN - pdfmetrics.stringWidth(value, "TravelExport", 11) - 8, y, value, 11, INK),
                               ("line", MARGIN, y + 21, WIDTH - MARGIN, y + 21, LINE)])
        elif "activity" in block:
            top = y + 9
            for line, size, color in block["activity"]:
                operations.append(("text", MARGIN + 12, top, line, size, color))
                top += size * 1.6
            operations.append(("line", MARGIN + 10, y + height - 6, WIDTH - MARGIN - 10, y + height - 6, LINE))
        else:
            top = y + (10 if block.get("background") else 0)
            for line in block["lines"]:
                operations.append(("text", MARGIN + block["indent"] + (12 if block.get("background") else 0), top,
                                   line, block["size"], block["color"]))
                top += block["size"] * 1.55
        y += height
    pages.append(operations)
    return pages, y + MARGIN


def render_trip(req, version, *, offline=False, format="pdf"):
    """返回内存中的文件字节，不在服务端留下用户行程文件。"""
    path = export_font()
    blocks = content_blocks(req, version, offline)
    pages, height = layout(blocks, format == "pdf")
    stream = BytesIO()
    if format == "pdf":
        doc = canvas.Canvas(stream, pagesize=(WIDTH, PAGE_HEIGHT), pageCompression=1)
        doc.setTitle(f"{req.destination_city}旅行行程")
        doc.setAuthor("行间")
        for index, operations in enumerate(pages):
            for kind, *args in operations:
                if kind == "text":
                    x, y, text, size, color = args
                    doc.setFillColor(color); doc.setFont("TravelExport", size)
                    doc.drawString(x, PAGE_HEIGHT - y - size, text)
                elif kind == "rect":
                    x, y, width, h, color = args
                    doc.setFillColor(color); doc.roundRect(x, PAGE_HEIGHT - y - h, width, h, 7, stroke=0, fill=1)
                else:
                    x, y, end_x, end_y, color = args
                    doc.setStrokeColor(color); doc.setLineWidth(.5); doc.line(x, PAGE_HEIGHT - y, end_x, PAGE_HEIGHT - end_y)
            doc.setFillColor(MUTED); doc.setFont("TravelExport", 9)
            doc.drawString(MARGIN, 22, "行间 · 随行查阅")
            doc.drawRightString(WIDTH - MARGIN, 22, f"{index + 1} / {len(pages)}")
            doc.showPage()
        doc.save()
    else:
        scale = 2
        image = Image.new("RGB", (WIDTH * scale, int(height * scale)), "white")
        draw = ImageDraw.Draw(image)
        fonts = {}
        for kind, *args in pages[0]:
            if kind == "text":
                x, y, text, size, color = args
                if size not in fonts:
                    fonts[size] = ImageFont.truetype(path, int(size * scale))
                font = fonts[size]
                draw.text((x * scale, y * scale), text, font=font, fill=color, anchor="lt")
            elif kind == "rect":
                x, y, width, h, color = args
                draw.rounded_rectangle((x * scale, y * scale, (x + width) * scale, (y + h) * scale), radius=14, fill=color)
            else:
                x, y, end_x, end_y, color = args
                draw.line((x * scale, y * scale, end_x * scale, end_y * scale), fill=color, width=1)
        image.save(stream, format="PNG", optimize=True)
    return stream.getvalue()

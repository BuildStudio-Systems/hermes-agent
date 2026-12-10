"""Simple new attachment sets: the model supplies data, not executable code or paths."""
import io
import json
import math
import re
from pathlib import Path
from threading import Lock

from gateway.png_delivery import _GENERATE, document_header_matches

_ERROR = "本次未能生成完整附件，未交付不完整的文件。请检查文件内容与格式要求。"
_FONT_LOCK = Lock()
_TYPES = {
    "docx": r"\bdocx\b|word|文字文档",
    "xlsx": r"\bxlsx\b|excel|电子表格",
    "pdf": r"pdf",
    "png": r"png",
}
_ADVANCED = re.compile(
    r"修改|转换|读取|上传|根据|上次|搜索|查询|原件|已有|发邮件|脚本|代码|模板|图表|工作表|合并|多页|"
    r"多张|多份|多个同名|复杂|函数|透视|渐变|印章|照片|插画|水印|白底|[a-z]{2,}\s*\(|logo|sheets|multi-page|"
    r"existing|attach(?:ed)|convert|edit\b|script|python|terminal|chart|lookup|vlookup|xlsxm|pptx|\.csv\b|\.zip\b",
    re.I,
)


def current_request(message):
    """Open WebUI prepends retrieved sources to the real user turn."""
    if isinstance(message, str):
        before, sep, query = message.rpartition("</context>")
        if (sep and query.startswith("\n") and "<context>" in before
                and "<source " in before and "</source>" in before and query.strip()):
            return query.strip()
    return message


def plan(reply, message):
    text = reply.request_text
    text_only = isinstance(message, str) or (isinstance(message, list) and all(
        isinstance(part, dict) and part.get("type") in ("text", "input_text")
        and isinstance(part.get("text"), str) for part in message))
    if (not text_only or not reply.generate or not _GENERATE.search(text)
            or len(text) > 5000 or _ADVANCED.search(text)):
        return None
    names = reply.names[:]
    if not names:
        names = ["There." + k for k, pattern in _TYPES.items() if re.search(pattern, text, re.I)]
    kinds = [Path(n).suffix[1:].lower() for n in names]
    if (not 2 <= len(names) <= 4 or len(set(kinds)) != len(names)
            or any(k not in _TYPES for k in kinds)
            or any(not re.fullmatch(r"[\w-][\w.-]*", n) or len(n.encode()) > 160 for n in names)):
        return None
    if "png" in kinds and not re.search(r"圆形|圆点|圆圈|方形|方块|矩形|三角形|circle|square|rectangle|triangle", text, re.I):
        if not re.fullmatch(r"(?:请|帮我|一次|同时|性|生成|创建|制作|并|下载|可|返回|附件|文件|测试|示例|和|及|四份|四个|word|excel|pdf|png|docx|xlsx|[，,。！、\s])+", text, re.I):
            return None
    if any(k not in kinds and re.search(pattern, text, re.I) for k, pattern in _TYPES.items()):
        return None
    schema = {
        "docx": "docx 为正文字符串，用换行分段",
        "pdf": "pdf 为正文字符串",
        "xlsx": "xlsx 为二维数组，首行列名，数字用数值，简单四则运算公式用等号开头字符串",
        "png": 'png 为对象，键 shape (circle/square/rectangle/triangle)、color (#RRGGBB)、width 和 height (整数像素)，背景透明',
    }
    hint = ("\n[There 附件渲染器] 仅返回一个合法 JSON 对象，系统自动生成文件。"
            "按用户要求填写真实内容，不要文件名、工具、脚本、解释或 Markdown。"
            "顶层键必须恰好是 " + ", ".join(kinds) + "。" + "。".join(schema[k] for k in kinds))
    return dict(zip(kinds, names)), hint


def _require(ok):
    if not ok:
        raise ValueError("invalid attachment data")


def _text(value):
    _require(isinstance(value, str) and 0 < len(value) <= 6000 and value.strip())
    _require(not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value))
    return value


def _pdf(stream, value):
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.pdfbase import pdfmetrics
    from reportlab.lib.utils import simpleSplit
    font = "Helvetica"
    if not value.isascii():
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        font = "STSong-Light"
        with _FONT_LOCK:
            if font not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(UnicodeCIDFont(font))
    page = Canvas(stream, pagesize=(595, 842))
    y = 786
    for line in value.splitlines():
        for row in simpleSplit(line, font, 16, 495) or [""]:
            if y < 50:
                page.showPage()
                y = 786
            while True:
                end = min(len(row), 120)
                while end > 1 and pdfmetrics.stringWidth(row[:end], font, 16) > 495:
                    end -= 1
                if y < 50:
                    page.showPage()
                    y = 786
                page.setFont(font, 16)
                page.drawString(50, y, row[:end])
                y -= 23
                row = row[end:]
                if not row:
                    break
    page.save()


def _render(kind, value):
    buf = io.BytesIO()
    if kind == "docx":
        from docx import Document
        doc = Document()
        for line in _text(value).splitlines():
            doc.add_paragraph(line)
        doc.save(buf)
    elif kind == "pdf":
        _pdf(buf, _text(value))
    elif kind == "xlsx":
        from openpyxl import Workbook
        book = Workbook()
        sheet = book.active
        _require(isinstance(value, list) and 1 <= len(value) <= 200)
        for i, row in enumerate(value, 1):
            _require(isinstance(row, list) and 1 <= len(row) <= 32)
            for j, v in enumerate(row, 1):
                if isinstance(v, str):
                    _require(len(v) <= 512)
                    if v.startswith("="):
                        _require(len(v) <= 128 and re.fullmatch(
                            r"=(?:[A-Z]{1,2}[1-9][0-9]{0,2}|[0-9]+(?:\.[0-9]+)?)"
                            r"(?:[+*/-](?:[A-Z]{1,2}[1-9][0-9]{0,2}|[0-9]+(?:\.[0-9]+)?))*", v))
                else:
                    _require(v is None or (isinstance(v, (int, float)) and math.isfinite(v)))
                sheet.cell(i, j, v)
        book.save(buf)
    elif kind == "png":
        from PIL import Image, ImageDraw
        _require(isinstance(value, dict) and set(value) == {"width", "height", "color", "shape"})
        w, h, color, shape = (value[k] for k in ("width", "height", "color", "shape"))
        _require(all(type(n) is int and 16 <= n <= 2048 for n in (w, h)))
        _require(isinstance(color, str) and re.fullmatch("#[a-fA-F0-9]{6}", color))
        _require(shape in ("circle", "square", "rectangle", "triangle"))
        im = Image.new("RGBA", (w, h))
        draw = ImageDraw.Draw(im)
        x, y, r = w // 2, h // 2, min(w, h) // 3
        box = (x-r, y-r, x+r, y+r)
        if shape == "circle":
            draw.ellipse(box, fill=color)
        elif shape == "triangle":
            draw.polygon([(x, y-r), (x-r, y+r), (x+r, y+r)], fill=color)
        else:
            draw.rectangle(box if shape == "square" else (w//6, h//6, w-w//6, h-h//6), fill=color)
        im.save(buf, "PNG")
    return buf.getvalue()


def deliver(reply, names, answer, validate):
    """Build everything first. Only publish after every member passes validation."""
    try:
        _require(isinstance(answer, str) and len(answer) <= 32000)
        data = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", answer.strip(), flags=re.I))
        _require(isinstance(data, dict) and data.keys() == names.keys())
        outputs = [(reply.target(name), _render(kind, data[kind])) for kind, name in names.items()]
        for folder in {path.parent for path, _ in outputs}:
            folder.mkdir(mode=0o700, parents=True, exist_ok=False)
            _require(folder.resolve(strict=True) == folder)
        for path, content in outputs:
            with path.open("xb") as f:
                f.write(content)
            _require(reply.current_document(path) and validate(str(path)) == str(path))
            _require(reply.valid(str(path), validate) if path.suffix.lower() == ".png"
                     else document_header_matches(path))
        return "\n".join(f'MEDIA:"{path}"' for path, _ in outputs)
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("Attachment set rejected (%s)", type(exc).__name__)
        return _ERROR


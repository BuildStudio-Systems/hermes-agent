"""Validate local PNG delivery for explicit There chat image requests."""
import json
import re
import struct
import zipfile
from pathlib import Path


def _text(message):
    if isinstance(message, str):
        return message
    if not isinstance(message, list):
        return ""
    return " ".join(
        part["text"] for part in message if isinstance(part, dict)
        and part.get("type") in {"text", "input_text"} and isinstance(part.get("text"), str)
    )


_TRANSPARENT = re.compile(r"透明底|透明背景|背景透明|transparent background|transparent png", re.I)
_UUID = re.compile(r"(?<![\w/-])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![\w/-])", re.I)
_NO_PNG = "本次未取得可交付的 PNG 图片。"
_NO_ALPHA = "本次未取得具有透明背景的 PNG 图片。"


def png_request(message):
    text = _text(message)
    return bool(_TRANSPARENT.search(text) or "png" in text.lower())


_OFFICE_PARTS = {".docx": "word/document.xml", ".xlsx": "xl/workbook.xml", ".pptx": "ppt/presentation.xml"}
_DOCUMENT = re.compile(r"docx|xlsx|pptx|pdf|\bword\b|\bexcel\b|powerpoint|文档附件", re.I)
_NO_DOCUMENT = "本次未取得可交付的文档附件。"


def attachment_request(message):
    return png_request(message) or bool(_DOCUMENT.search(_text(message)))


def document_header_matches(path):
    """Bound checks before opening Office ZIPs. Do not unpack or execute documents."""
    with path.open("rb") as f:
        if path.suffix.lower() == ".pdf":
            if f.read(5) != b"%PDF-":
                return False
            f.seek(max(0, path.stat().st_size - 4096))
            return b"%%EOF" in f.read(4096)
        if f.read(4) != b"PK\x03\x04":
            return False
        # Bound memory spent on archive metadata, including malformed Zip64 input.
        f.seek(max(0, path.stat().st_size - 65557))
        tail = f.read(65557)
        index = tail.rfind(b"PK\x05\x06")
        if index < 0 or len(tail) - index < 22:
            return False
        disk, start_disk, entries, total, size, offset, comment = struct.unpack_from("<4H2IH", tail, index+4)
        if (disk or start_disk or entries != total or total > 8192 or size > 4*1024*1024
                or index + 22 + comment != len(tail) or b"PK\x06\x07" in tail[max(0,index-20):index]):
            return False
        with zipfile.ZipFile(f) as archive:
            return all(name in archive.NameToInfo for name in ("[Content_Types].xml", _OFFICE_PARTS[path.suffix.lower()]))


_ROUTE = re.compile(r"/api/v1/agent-files/|/v1/files/[0-9a-f]{32}\b", re.I)
_GENERATE = re.compile(r'生成|制作|新建|创建|导出|做一|做个|另存|重新做|create|generate|export|make a', re.I)
_NAME = re.compile(r'[\w.-]+\.(?:docx|xlsx|pptx|pdf|png)\b', re.I)


def clean_history(history):
    # Do not mutate the persisted messages. Keep labels, not delivery capabilities.
    def scrub(text):
        text = re.sub(r'/cache/(?:documents|images)/[^\s\x22\x27()]+', '[previous output]', text)
        return re.sub(r'(?:https?://[^/\s]+)?/(?:api/v1/agent-files|v1/files)/[a-f0-9]{32}(?:/[^\s)<>]*)?',
                      '[previous attachment]', text, flags=re.I)

    def clean(message):
        if not isinstance(message, dict):
            return message
        item = message.copy()
        content = item.get('content')
        if isinstance(content, str):
            item['content'] = scrub(content)
        elif isinstance(content, list):
            item['content'] = [dict(part, text=scrub(part['text']))
                               if isinstance(part, dict) and isinstance(part.get('text'), str)
                               else part for part in content]
        return item

    return [clean(m) for m in history] if history else history


class PngReply:
    def __init__(self, message, cache):
        self.cache = cache.resolve()
        self.wants_png = png_request(message)
        self.transparent = bool(_TRANSPARENT.search(_text(message)))
        self.outputs = []
        self.batch = None
        self.turn_hint = ""
        self.output_target = None
        self.request_text = _text(message)
        self.generate = bool(_GENERATE.search(_text(message))) or not re.search(
            r'重发|重新发送|重新交付|再次发送|原样发送|再发一次|resend|send again', _text(message), re.I)
        self.terminal_ok = False
        self.names = list(dict.fromkeys(_NAME.findall(_text(message))))
        self.slots = {}

    def target(self, name):
        root = self.cache if name.lower().endswith(".png") else self.cache.parent / "documents"
        return root / self.batch / name

    def instructions(self, prompt):
        from uuid import uuid4
        self.batch = uuid4().hex
        guide = delivery_instructions(prompt, self.cache, self.batch)
        if self.generate and 1 < len(self.names) <= 10 and all(len(n.encode()) <= 180 for n in self.names):
            import sys
            self.slots = {f"__THERE_FILE_{i}__": self.target(n) for i, n in enumerate(self.names, 1)}
            self.turn_hint = (
                f"\n仅用 terminal 和 {sys.executable} 执行内联 Python。必须用下面的字符串占位符作为文件路径，"
                "系统执行前自动代填本轮路径。不可另建随机目录。逐个用 Path(path).parent.mkdir(parents=True, exist_ok=True)。\n"
                + "\n".join(f"{path.name} 保存为 '{slot}'" for slot, path in self.slots.items())
                + "\n完成后返回本轮附件，不使用旧数据。"
            )
        if self.generate and len(self.names) == 1:
            name = next(iter(self.names))
            if len(name.encode("utf-8")) <= 180:
                target = self.target(name)
                import sys
                self.output_target = target
                self.turn_hint = (
                    f"\n仅用 terminal 和 {sys.executable} 直接运行内联 Python。"
                    "在 Python 中使用 output_path = '__THERE_OUTPUT__'，网关会自动替换这个字符串为本轮完整路径。"
                    "用 pathlib.Path(output_path).parent.mkdir(parents=True, exist_ok=True) 创建目录。不要自行推测路径。"

                    f"\n[There 文件交付] 本次必需保存的完整文件路径为 {target} 。"
                    "只处理本条消息中的数据，不沿用历史数据或目录。"
                    f"创建父目录，完成后只输出一行 MEDIA:{target}"
                )
                guide += (
                    f"\nExact required file for THIS TURN: {target}\n"
                    f"Use this literal Python assignment: output_path = {str(target)!r}\n"
                    "Create its parent with pathlib.Path(output_path).parent.mkdir(parents=True, exist_ok=True). "
                    "Do not choose a different folder. Return only the following line after saving:\n"
                    f"MEDIA:{target}"
                )
        return guide

    def bind_output(self, calls):
        # Resolve only an explicit, quoted output slot before normal tool checks.
        if self.slots:
            for call in calls:
                fn = call.function
                if fn.name != "terminal" or not isinstance(fn.arguments, str):
                    continue
                try:
                    args = json.loads(fn.arguments)
                except ValueError:
                    continue
                cmd = args.get("command") if isinstance(args, dict) else None
                if isinstance(cmd, str):
                    for key, dest in self.slots.items():
                        if re.fullmatch(r"[\w./:-]+", str(dest)):
                            cmd = re.sub(r"""(['"])""" + key + r"""\1""",
                                         lambda m: m[1] + str(dest) + m[1], cmd)
                    if cmd != args["command"]:
                        args["command"] = cmd
                        fn.arguments = json.dumps(args, ensure_ascii=False)
            return
        if not self.output_target or not re.fullmatch(r"[\w./:-]+", str(self.output_target)):
            return
        for call in calls:
            fn = call.function
            if fn.name != "terminal" or not isinstance(fn.arguments, str):
                continue
            try:
                args = json.loads(fn.arguments)
            except ValueError:
                continue
            command = args.get("command") if isinstance(args, dict) else None
            if not isinstance(command, str):
                continue
            bound = re.sub(r"""(['"])__THERE_OUTPUT__\1""",
                           lambda m: m[1] + str(self.output_target) + m[1], command)
            # A common model-generated output alias is documents/<stem>/<name>.
            # Bind it before execution, never read an old file from that alias.
            target = self.output_target
            if (target.stem not in {"", ".", ".."} and len(target.stem) <= 128
                    and not re.fullmatch(r"[a-fA-F0-9]{32}", target.stem)
                    and not re.search(r"修改|编辑|读取|根据|原件|edit|read|existing", self.request_text, re.I)):
                alias = target.parent.parent / target.stem
                bound = re.sub(r"""(?<![\w./-])""" + re.escape(str(alias)) +
                               r"""(?=(?:/""" + re.escape(target.name) + r""")?/?(?:['"\s;]|$))""",
                               lambda _: str(target.parent), bound)
            if bound != command:
                args["command"] = bound
                fn.arguments = json.dumps(args, ensure_ascii=False)

    def current_document(self, path):
        # The random per-request directory is assigned before the model runs.
        root = self.target(path.name).parent
        return (path.parent == root and not path.is_symlink() and path.is_file()
                and path.resolve(strict=True) == path and path.stat().st_nlink == 1)

    def recover_outputs(self, validate):
        # Do not scan unrelated folders, guess by timestamp or recover partial sets.
        if not (self.generate and self.terminal_ok and self.batch and 1 <= len(self.names) <= 10):
            return []
        found = []
        try:
            for name in self.names:
                path = self.target(name)
                if not self.current_document(path) or validate(str(path)) != str(path):
                    return []
                if path.suffix.lower() == ".png":
                    if not self.valid(str(path), validate):
                        return []
                elif not document_header_matches(path):
                    return []
                found.append(str(path))
        except (ValueError, OSError, zipfile.BadZipFile, EOFError, RuntimeError):
            return []
        return found

    def next_hint(self, validate):
        if not self.slots:
            return self.turn_hint
        files = self.recover_outputs(validate)
        if not files:
            return self.turn_hint
        return ("\n[There] 已检查到本轮全部文件。不要重复生成。若无其他要求，立即结束工具调用，"
                "直接输出以下交付行。\n" + "\n".join(f'MEDIA:"{file}"' for file in files))

    def record(self, name, result):
        if name not in ("image_generate", "terminal"):
            return
        try:
            receipt = json.loads(result) if isinstance(result, str) else result
        except ValueError:
            return
        if name == "terminal":
            self.terminal_ok = isinstance(receipt, dict) and receipt.get("exit_code") == 0 and not receipt.get("error")
            return
        if isinstance(receipt, dict) and receipt.get("success") is True:
            path = receipt.get("image")
            if isinstance(path, str) and path.lower().endswith(".png") and path not in self.outputs:
                self.outputs.append(path)

    def valid(self, raw, validate):
        from PIL import Image

        try:
            safe = validate(raw)
            if not safe:
                return False
            path = Path(safe).resolve(strict=True)
            if not path.is_relative_to(self.cache) or path.suffix.lower() != ".png":
                return False
            if self.batch and self.generate and raw not in self.outputs and not self.current_document(path):
                return False
            if path.stat().st_size > 64 * 1024 * 1024:
                return False
            with Image.open(path, formats=["PNG"]) as im:
                if im.width * im.height > 32_000_000:
                    return False
                im.verify()
            with Image.open(path, formats=["PNG"]) as im:
                im.load()
                if self.transparent:
                    low, high = im.convert("RGBA").getchannel("A").getextrema()
                    return low == 0 and high > 0
            return True
        except (OSError, ValueError, SyntaxError, RuntimeError, Image.DecompressionBombError):
            return False

    def finish(self, text, validate, directives):
        unavailable = (_NO_ALPHA if self.transparent else _NO_PNG) if self.wants_png else _NO_DOCUMENT
        delivered = set()
        rejected = False

        def check(match):
            nonlocal rejected
            raw = match.group("path").strip("`\042'")
            suffix = Path(raw).suffix.lower()
            if suffix in _OFFICE_PARTS or suffix == ".pdf":
                safe = validate(raw)
                try:
                    if (safe and (not self.batch or not self.generate or self.current_document(Path(safe)))
                            and document_header_matches(Path(safe))):
                        delivered.add(raw)
                        return match.group(0)
                except (ValueError, OSError, zipfile.BadZipFile, EOFError):
                    pass
                rejected = True
                return _NO_DOCUMENT
            if suffix != ".png":
                return match.group(0)
            if not self.valid(raw, validate):
                rejected = True
                return unavailable
            delivered.add(raw)
            return match.group(0)

        # Public URLs are minted by the publisher *after* this stage. A model
        # supplied URL (including one with the correct basename) is never proof.
        stale = bool(_ROUTE.search(text))
        if stale:
            text = "\n".join(line for line in text.splitlines() if not _ROUTE.search(line))
        checked = directives.sub(check, text)
        if not self.outputs and (not delivered or rejected or stale or len(delivered) < len(self.names)):
            current = self.recover_outputs(validate)
            if current and delivered.issubset(current):
                return "\n".join(f'MEDIA:"{path}"' for path in current)
            if stale and not delivered:
                return unavailable
        # A bare upload UUID is not evidence of an edited output. Never look it up.
        bare_claim = _UUID.search(checked) and re.search(r"下载|透明底|附件|download|attachment", checked, re.I)
        extra = []
        for path in self.outputs:
            if path not in delivered and self.valid(path, validate):
                if not any(char in path for char in '\r\n"'):
                    extra.append(f'MEDIA:"{path}"')
        if bare_claim and not delivered and not directives.search(checked):
            checked = "" if extra else unavailable
        if (self.outputs or rejected) and not extra and not delivered and not directives.search(checked):
            return unavailable
        return "\n".join(filter(None, [checked, *extra]))


def delivery_instructions(prompt, images, batch=None):
    """Keep file generation in the managed Python runtime and approved cache roots."""
    import sys
    import shlex
    from uuid import uuid4

    batch = batch or uuid4().hex
    image_dir = images / batch
    doc_dir = images.parent / "documents" / batch
    guide = (
        "For requested downloadable files, use the terminal tool with a command string. "
        f"Use {shlex.quote(sys.executable)} for Python (Pillow, python-docx, openpyxl, reportlab). "
        "Do not install software. Use the libraries directly, not manual XML. "
        f"Create only the needed output directories. Save every PNG under {image_dir} "
        f"and DOCX/XLSX/PDF under {doc_dir}. "
        "Check generated files with Python, never read_file on binary files. "
        "Never construct links or reuse previous IDs. For new documents use only this request directory. "
        "For each completed file include one separate line MEDIA:/absolute/path/to/file "
        "in the final answer. Never print base64, UUIDs or code in place of attachments."
    )
    return (prompt + "\n\n" if prompt else "") + guide

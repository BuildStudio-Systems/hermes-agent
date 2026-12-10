import base64
import json

import pytest
from PIL import Image

from gateway.platforms.api_server import _resolve_media_to_data_urls, _StreamingMediaResolver
from gateway.platforms.base import MEDIA_TAG_CLEANUP_RE, validate_media_delivery_path
from gateway.png_delivery import PngReply, png_request


CLAIM = "透明底印章 PNG：\n`94ef8e90-9471-4335-8e75-0eaad228c14d`\n可以直接下载。"


@pytest.fixture
def output(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cache = tmp_path / "cache" / "images"
    cache.mkdir(parents=True)
    path = cache / "new image.png"
    im = Image.new("RGBA", (3, 3))
    im.putpixel((0, 0), (255, 0, 0, 255))
    im.save(path)
    return path


def finish(reply, text):
    return reply.finish(text, validate_media_delivery_path, MEDIA_TAG_CLEANUP_RE)


@pytest.mark.parametrize("stream", [True, False])
def test_verified_bytes_reach_chat(output, stream):
    reply = PngReply("弄成透明底", output.parent)
    reply.record("image_generate", json.dumps({"success": True, "image": str(output)}))
    answer = finish(reply, CLAIM)
    if stream:
        resolver = _StreamingMediaResolver(_resolve_media_to_data_urls)
        answer = "".join(x for ch in answer for x in resolver.feed(ch)) + "".join(resolver.finish())
    else:
        answer = _resolve_media_to_data_urls(answer)
    expected = base64.b64encode(output.read_bytes()).decode()
    assert answer == f"![image](data:image/png;base64,{expected})"


@pytest.mark.parametrize("mode", ["opaque", "empty", "damaged", "missing", "wrong-tool", "failed", "outside"])
def test_no_false_transparent_delivery(output, mode):
    reply = PngReply("透明底", output.parent)
    if mode in {"opaque", "empty"}:
        Image.new("RGBA", (3, 3), (0, 0, 0, 255 if mode == "opaque" else 0)).save(output)
    elif mode == "damaged":
        output.write_bytes(b"not a PNG")
    elif mode == "missing":
        output.unlink()
    elif mode == "outside":
        output = output.rename(output.parents[1] / "original.png")
    reply.record("search" if mode == "wrong-tool" else "image_generate",
                 {"success": mode != "failed", "image": str(output)})
    assert finish(reply, CLAIM) == "本次未取得具有透明背景的 PNG 图片。"


def test_existing_directive_not_duplicated(output):
    reply = PngReply("生成 PNG", output.parent)
    reply.record("image_generate", {"success": True, "image": str(output)})
    text = f'MEDIA:"{output}"'
    assert finish(reply, text) == text


def test_multimodal_prompt():
    assert png_request([{"type": "text", "text": "弄成透明底"}, {"type": "image_url"}])
    assert not png_request([{"type": "image_url", "image_url": {"url": "x.png"}}])

@pytest.mark.asyncio
async def test_api_agent_uses_verified_final_for_stream_and_preserves_progress(output, monkeypatch):
    from unittest.mock import MagicMock
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter

    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    streamed, progress = [], []

    def create(**callbacks):
        agent = MagicMock()

        def run(**kwargs):
            callbacks["stream_delta_callback"](CLAIM)
            callbacks["tool_complete_callback"]("call", "image_generate", {}, {"success": True, "image": str(output)})
            return {"final_response": CLAIM, "messages": []}

        agent.run_conversation.side_effect = run
        return agent

    monkeypatch.setattr(adapter, "_create_agent", create)
    result, _ = await adapter._run_agent(
        "弄成透明底", [], verify_attachment_reply=True, stream_delta_callback=streamed.append,
        tool_complete_callback=lambda *args: progress.append(args[0]),
    )
    assert progress == ["call"]
    assert streamed == [result["final_response"]]
    assert CLAIM not in streamed[0]
    assert base64.b64encode(output.read_bytes()).decode() in _resolve_media_to_data_urls(streamed[0])

@pytest.mark.parametrize("ext,part", [("docx","word/document.xml"), ("xlsx","xl/workbook.xml"), ("pptx","ppt/presentation.xml"), ("pdf",None)])
def test_document_delivery(tmp_path, ext, part):
    import zipfile
    from gateway.png_delivery import attachment_request
    assert attachment_request("请给我 " + ext)
    reply = PngReply(ext, tmp_path)
    path = tmp_path / ("文件." + ext)
    if part:
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            z.writestr(part, "<document/>")
    else:
        path.write_bytes(b"%PDF-1.7\n%%EOF\n")
    text = f'MEDIA:"{path}"'
    assert finish(reply, text) == text
    path.write_bytes(b"this is a renamed plain text file")
    assert finish(reply, text) == "本次未取得可交付的文档附件。"
    assert finish(reply, CLAIM) == "本次未取得可交付的文档附件。"


def test_delivery_locations_and_runtime(tmp_path):
    from gateway.png_delivery import delivery_instructions
    import sys
    images = tmp_path / "cache" / "images"
    a = delivery_instructions("prior", images)
    b = delivery_instructions(None, images)
    assert a.startswith("prior\n\n")
    assert str(images) in a and str(images.parent / "documents") in a
    assert sys.executable in a and "openpyxl" in a and "reportlab" in a
    assert a.split(str(images))[1][:33] != b.split(str(images))[1][:33]

def test_history_redacts_only_ephemeral_copy():
    from gateway.png_delivery import clean_history
    url = "https://example.com/api/v1/agent-files/" + "a"*32 + "/same.xlsx"
    history = [{"role":"assistant","content":"[same.xlsx]("+url+")"},
               {"role":"assistant","content":[{"type":"text","text":url}]}]
    sanitized = clean_history(history)
    assert "a"*32 not in str(sanitized)
    assert "same.xlsx" in sanitized[0]["content"]
    assert history[1]["content"][0]["text"] == url


def test_same_name_is_bound_to_request_and_owner(output):
    import zipfile
    from gateway.chat_file_artifacts import ChatFileArtifactStore, ChatFileArtifactNotFound
    root = output.parent.parent
    store = ChatFileArtifactStore(root/"test.sqlite",snapshot_root=root/"documents"/"deliveries")
    ids = []
    old = None
    for value in ("first","second"):
        reply = PngReply("generate same.xlsx",output.parent)
        reply.instructions(None)
        path = root/"documents"/reply.batch/"same.xlsx"
        path.parent.mkdir(parents=True)
        with zipfile.ZipFile(path,"w") as f:
            f.writestr("[Content_Types].xml","<Types/>")
            f.writestr("xl/workbook.xml",value)
        stale = "[same.xlsx](/api/v1/agent-files/" + (ids[-1] if ids else "b"*32) + "/same.xlsx)"
        assert finish(reply, stale) == "本次未取得可交付的文档附件。"
        reply.record("terminal",{"exit_code":0})
        assert finish(reply, stale) == f'MEDIA:"{path}"'
        if old:
            assert finish(reply,f'MEDIA:"{old}"') == f'MEDIA:"{path}"'
        assert finish(reply,stale+f'\nMEDIA:"{path}"').strip() == f'MEDIA:"{path}"'
        artifact = store.publish(str(path),owner_id="owner")
        ids.append(artifact.artifact_id)
        old = path
    assert ids[0] != ids[1]
    for i,key in enumerate(ids):
        with pytest.raises(ChatFileArtifactNotFound):
            store.resolve(key,owner_id="unrelated")
        with zipfile.ZipFile(store.resolve(key,owner_id="owner").path) as f:
            assert f.read("xl/workbook.xml") == (b"first",b"second")[i]


def test_no_fallback_to_previous_document(output):
    reply = PngReply("generate same.xlsx",output.parent)
    reply.instructions(None)
    reply.record("terminal",{"exit_code":0})
    assert finish(reply, "[Download same.xlsx](/api/v1/agent-files/"+"0"*32+"/word.docx)") == "本次未取得可交付的文档附件。"

def test_current_target_is_explicit_and_old_paths_removed(output):
    from gateway.png_delivery import clean_history
    request = PngReply("生成 same726.xlsx", output.parent)
    guide = request.instructions(None)
    dest = output.parent.parent/"documents"/request.batch/"same726.xlsx"
    assert str(dest) in guide and guide.endswith("MEDIA:"+str(dest))
    prior = [{"content":"MEDIA:/srv/cache/documents/old/same726.xlsx"}]
    assert "old/same726" not in clean_history(prior)[0]["content"]


def test_turn_output_slot_is_explicit_and_isolated(tmp_path):
    from pathlib import Path
    import json
    from types import SimpleNamespace
    def call(name):
        return SimpleNamespace(function=SimpleNamespace(name=name, arguments=json.dumps(
            {"command": "out='__THERE_OUTPUT__' # __THERE_OUTPUT__", "timeout": 10})))
    seen = set()
    for _ in range(2):
        reply = PngReply("generate same.xlsx", tmp_path/"images")
        reply.instructions(None)
        from pathlib import PurePosixPath
        reply.output_target = PurePosixPath("/srv/cache/documents")/reply.batch/"same.xlsx"
        tool, other = call("terminal"), call("other")
        original = other.function.arguments
        reply.bind_output([tool, other])
        assert original == other.function.arguments
        args = json.loads(tool.function.arguments)
        assert args == {"command": f"out='{reply.output_target}' # __THERE_OUTPUT__", "timeout": 10}
        seen.add(args["command"])
    assert len(seen) == 2


def test_stem_alias_is_bound_before_writing_not_recovered_from_disk(tmp_path):
    import json
    from pathlib import PurePosixPath
    from types import SimpleNamespace
    for prompt, change in [("生成 same.xlsx", True), ("修改原件 same.xlsx", False)]:
        reply = PngReply(prompt, tmp_path/"images")
        reply.instructions(None)
        reply.output_target = PurePosixPath("/srv/cache/documents")/reply.batch/"same.xlsx"
        base = "/srv/cache/documents/same"
        cmd = f"mkdir -p {base} && python -c 'w.save(\"{base}/same.xlsx\")' # {base}/other.xlsx {base}old"
        fn = SimpleNamespace(name="terminal",arguments=json.dumps({"command":cmd}))
        reply.bind_output([SimpleNamespace(function=fn)])
        assert json.loads(fn.arguments)["command"] == (cmd.replace(base,str(reply.output_target.parent),2) if change else cmd)


def test_mixed_same_name_png_rejects_prior_turn_and_recovers_only_complete_set(output):
    import shutil
    import zipfile
    old = None
    for label in ("alpha","bravo"):
        r = PngReply("generate pair.docx pair.pdf pair.png", output.parent)
        r.instructions(None)
        word, pdf, png = r.slots.values()
        word.parent.mkdir(parents=True)
        png.parent.mkdir(parents=True)
        with zipfile.ZipFile(word,"w") as z:
            z.writestr("[Content_Types].xml","<Types/>")
            z.writestr("word/document.xml",label)
        pdf.write_bytes(b"%PDF-1.4\\n" + label.encode() + b"\\n%%EOF\\n")
        r.record("terminal",{"exit_code":0})
        assert not r.recover_outputs(validate_media_delivery_path)
        assert r.next_hint(validate_media_delivery_path) == r.turn_hint
        if old:
            assert str(old) not in finish(r,f'MEDIA:"{old}"')
        shutil.copyfile(output,png)
        assert finish(r,"done").splitlines() == [f'MEDIA:"{x}"' for x in (word,pdf,png)]
        hint = r.next_hint(validate_media_delivery_path)
        assert hint.count("MEDIA:") == 3 and str(png) in hint
        r.record("terminal", {"exit_code": 1})
        assert r.next_hint(validate_media_delivery_path) == r.turn_hint
        old = png

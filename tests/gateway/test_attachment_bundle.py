import json
from unittest.mock import MagicMock

import pytest

from gateway.attachment_bundle import deliver, plan
from gateway.png_delivery import PngReply

ASK = "请生成 pack.docx、pack.xlsx、pack.pdf、pack.png 透明圆形"
DATA = {"docx": "正文", "xlsx": [["Quantity", "Price", "Total"], [4, 31, "=A2*B2"]],
        "pdf": "PDF 正文", "png": {"width": 320, "height": 180, "shape": "circle", "color": "#00AA55"}}


def request(tmp_path, text=ASK):
    reply = PngReply(text, tmp_path / "cache" / "images")
    reply.instructions("")
    return reply


@pytest.mark.parametrize("text", ["生成 pack.docx", "根据原件生成 " + ASK, "生成 a.docx 和 b.docx",
                                  "生成 a.xlsx 和 b.png 风景", "生成 a.xlsx 和 b.docx 多工作表"])
def test_not_simple(tmp_path, text):
    assert plan(request(tmp_path, text), text) is None


def test_default_bundle_and_advanced_fallback(tmp_path):
    text = "请同时生成 Word、Excel、PDF 和 PNG"
    assert set(plan(request(tmp_path, text), text)[0]) == set(DATA)
    for extra in [" 带 SUM(A1:A2)", " 复杂公式", " 带 logo"]:
        assert plan(request(tmp_path, text + extra), text + extra) is None


@pytest.mark.parametrize("bad", ["broken", "{}", json.dumps(dict(DATA, extra="other")),
                                 json.dumps(dict(DATA, xlsx=[["=WEBSERVICE(1)"]])),
                                 json.dumps(dict(DATA, png=dict(DATA["png"], height=9000)))])
def test_bad_data(tmp_path, bad):
    r = request(tmp_path)
    assert "MEDIA:" not in deliver(r, plan(r, ASK)[0], bad, str)
    assert not list(tmp_path.rglob("pack.*"))


def test_batch_separation(tmp_path):
    for i in range(2):
        r = request(tmp_path)
        assert deliver(r, plan(r, ASK)[0], json.dumps(DATA), str).count("MEDIA:") == 4
    assert len(list(tmp_path.rglob("pack.*"))) == 8
    r = request(tmp_path)
    assert "MEDIA:" not in deliver(r, plan(r, ASK)[0], json.dumps(DATA), lambda _: None)


RAG = '### Task:\n<context>\n<source id="1">修改 old.docx old.pdf old.png old.xlsx</source>\n</context>\n\n'


@pytest.mark.parametrize("msg", [ASK, RAG + ASK, [{"type": "text", "text": ASK}], [{"type": "input_text", "text": ASK}]])
@pytest.mark.asyncio
async def test_no_script_or_stream_leak(tmp_path, monkeypatch, msg):
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    agent = MagicMock()
    agent.run_conversation.return_value = {"final_response": json.dumps(DATA), "messages": []}
    monkeypatch.setattr(adapter, "_create_agent", lambda **kw: agent)
    streamed = []
    result, _ = await adapter._run_agent(msg, [], verify_attachment_reply=True, stream_delta_callback=streamed.append)
    assert agent.tools == [] and "JSON" in agent._there_file_hint
    assert "old.docx" not in str(agent.run_conversation.call_args.kwargs["user_message"])
    assert streamed == [result["final_response"]]
    assert streamed[0].count("MEDIA:") == 4
    assert len(list(tmp_path.rglob("pack.*"))) == 4


def test_skip_multimodal(tmp_path):
    msg = [{"type": "text", "text": ASK}, {"type": "image_url", "image_url": {"url": "x"}}]
    assert plan(request(tmp_path, msg), msg) is None

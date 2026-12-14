import asyncio

import httpx

from anysql.config import LLMConfig
from anysql.core.llm_client import LLMClient


def test_default_node_model_reaches_ollama_without_truncating_hf_path():
    expected = "hf.co/unsloth/Qwen3.8-27B-GGUF:UD-IQ3_S"
    config = LLMConfig()
    client = LLMClient()
    assert config.chat_model == client.chat_model == expected
    assert config.embed_model == client.embed_model == "qwen3-embedding:8b"
    captured = []

    def handle(request):
        import json
        captured.append((str(request.url), json.loads(request.content)))
        return httpx.Response(200, json={"response": "OK"})

    async def run():
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        try:
            assert await client.chat("Reply OK") == "OK"
        finally:
            await client.close()

    asyncio.run(run())
    assert captured[0][0] == "http://ccnode.briconbric.com:22545/api/generate"
    assert captured[0][1]["model"] == expected

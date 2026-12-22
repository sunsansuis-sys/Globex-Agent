"""本机 BGE 接入冒烟；仅发送合成文本，证据不含凭据和完整向量。"""
import asyncio
from dataclasses import replace
import json
import math
from pathlib import Path
import time

import httpx
from openai import AsyncOpenAI
from app.infrastructure.embedding.openai_embedding_client import OpenAIEmbeddingClient
from app.infrastructure.settings import load_settings


async def main(output):
    result = {}
    async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
        health = await client.get('http://127.0.0.1:8001/health')
        health.raise_for_status()
        result['health'] = health.json()
        for name, body, expected in [
            ('unknown_model', {'model': 'wrong', 'input': '测试'}, 400),
            ('empty_input', {'model': 'BAAI/bge-m3', 'input': []}, 400),
            ('wrong_dimension', {'model': 'BAAI/bge-m3', 'input': '测试', 'dimensions': 512}, 422),
            ('overlong_input', {'model': 'BAAI/bge-m3', 'input': '测试' * 9000}, 413),
        ]:
            response = await client.post('http://127.0.0.1:8001/v1/embeddings', json=body)
            result[name] = response.status_code
            assert response.status_code == expected, name
    settings = replace(load_settings(require_llm_key=False),
                       embedding_base_url='http://127.0.0.1:8001/v1',
                       embedding_api_key='local-bge', embedding_model='BAAI/bge-m3', embedding_dim=1024)
    texts = ['轻便旅行背包', '适合旅行的轻量双肩背包', '数据库连接池配置']
    started = time.perf_counter()
    vectors = await OpenAIEmbeddingClient(settings).embed_batch(texts)
    result['client_seconds'] = round(time.perf_counter() - started, 3)
    assert len(vectors) == 3
    assert all(len(v) == 1024 and all(math.isfinite(x) for x in v) for v in vectors)
    result['norms'] = [round(math.sqrt(sum(x*x for x in v)), 6) for v in vectors]
    assert all(abs(n - 1) < 0.001 for n in result['norms'])
    scores = [sum(x*y for x,y in zip(vectors[0], v)) for v in vectors[1:]]
    result['similarities'] = scores
    assert scores[0] > scores[1]
    started = time.perf_counter()
    batch = await OpenAIEmbeddingClient(settings).embed_batch(['轻便旅行背包，适合日常通勤与短途出行。'] * 10)
    result['batch10_seconds'] = round(time.perf_counter() - started, 3)
    assert len(batch) == 10
    async with AsyncOpenAI(base_url=settings.embedding_base_url, api_key='local-bge') as client:
        response = await client.embeddings.create(model='BAAI/bge-m3', input=['验证 SDK 默认编码'])
        assert len(response.data[0].embedding) == 1024
        result['sdk_default_encoding'] = 'passed'
    result['passed'] = True
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('输出文件已存在，请使用新路径保留历史证据')
    asyncio.run(main(args.output))

"""本机 BGE-M3 稠密向量服务；仅使用已有权重，不下载模型。"""
from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import asynccontextmanager
import sys
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict

MODEL_ID = "BAAI/bge-m3"
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.infrastructure.embedding.bge_worker import DIMENSION, MAX_TOKENS, load_model


class EmbeddingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str
    input: str | list[str]
    encoding_format: Literal["float", "base64"] = "float"
    dimensions: Literal[1024] | None = None
    user: str | None = None


def create_app(model_path: Path, device: str = "cpu") -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        model = load_model(model_path, device)
        app.state.model = model
        app.state.lock = asyncio.Lock()
        yield

    app = FastAPI(title="本机 BGE-M3 embedding", lifespan=lifespan)

    @app.get("/health")
    async def health():
        return {"status": "ok", "model": MODEL_ID, "dimensions": DIMENSION, "device": device}

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": MODEL_ID, "object": "model", "owned_by": "local"}]}

    @app.post("/v1/embeddings")
    async def embeddings(req: EmbeddingRequest):
        if req.model != MODEL_ID:
            raise HTTPException(400, "未知模型；请使用 BAAI/bge-m3")
        texts = [req.input] if isinstance(req.input, str) else req.input
        if not 1 <= len(texts) <= 32 or any(not t.strip() for t in texts):
            raise HTTPException(400, "input 必须包含 1 至 32 条非空文本")
        if sum(len(t) for t in texts) > 131072:
            raise HTTPException(413, "批次过大，请分批请求")

        def encode():
            import numpy as np

            model = app.state.model
            lengths = [len(model.tokenizer.encode(t, truncation=False)) for t in texts]
            if max(lengths) > MAX_TOKENS:
                raise HTTPException(413, "单条文本超过 8192 token；未静默截断，请先分块")
            vectors = model.encode(texts, batch_size=2, normalize_embeddings=True,
                                   convert_to_numpy=True, show_progress_bar=False)
            if vectors.shape != (len(texts), DIMENSION) or not np.isfinite(vectors).all():
                raise HTTPException(500, "向量输出无效")
            data = []
            for index, vector in enumerate(vectors):
                value = (base64.b64encode(vector.astype("<f4").tobytes()).decode("ascii")
                         if req.encoding_format == "base64" else vector.tolist())
                data.append({"object": "embedding", "index": index, "embedding": value})
            return {"object": "list", "model": MODEL_ID, "data": data,
                    "usage": {"prompt_tokens": sum(lengths), "total_tokens": sum(lengths)}}

        # 模型在单个工作线程中串行调用，避免并发推理耗尽内存。
        async with app.state.lock:
            return await asyncio.to_thread(encode)

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-path", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    args = parser.parse_args()
    if not (args.model_path / "config.json").is_file():
        parser.error("模型目录不存在或缺少 config.json")
    import uvicorn

    uvicorn.run(create_app(args.model_path, args.device), host=args.host, port=args.port,
                access_log=False)

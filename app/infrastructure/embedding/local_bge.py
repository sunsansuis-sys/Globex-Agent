"""BGE-M3 离线客户端。单进程顺序读写，取消或超时后丢弃整个管道防止串包。"""
import asyncio
import json
import os
from pathlib import Path
import re

import numpy as np

from app.domain.catalog.ports.retrieval_ports import EmbeddingClient
from .bge_worker import DIMENSION


class LocalBGE(EmbeddingClient):
    def __init__(self, python, model_dir, device="cpu"):
        if device not in ("cpu", "cuda"):
            raise ValueError("无效推理设备")
        self.python = str(Path(python).resolve(strict=True))
        self.model_dir = str(Path(model_dir).resolve(strict=True))
        self.device = device
        self.lock = asyncio.Lock()
        self.process = None
        self.version = None

    async def start(self):
        async with self.lock:
            if self.process is not None:
                raise RuntimeError("本地模型已启动")
            worker = Path(__file__).with_name("bge_worker.py")
            env = {k: v for k, v in os.environ.items() if k.upper() in {
                "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERNAME", "USERPROFILE", "CUDA_PATH",
                "LOCALAPPDATA", "PROGRAMDATA", "APPDATA", "NUMBER_OF_PROCESSORS"}}
            self.process = await asyncio.create_subprocess_exec(
                self.python, "-I", "-B", str(worker), self.model_dir, self.device, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
            try:
                line = await asyncio.wait_for(self.process.stdout.readline(), 180)
                if not re.fullmatch(rb"[0-9a-f]{64}\n", line):
                    raise RuntimeError("本地模型未就绪")
                self.version = "bge-m3:dense-v1:" + line.decode().strip()
            except BaseException:
                await self._stop()
                raise

    async def _stop(self):
        proc, self.process = self.process, None
        if proc is not None:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()

    async def close(self):
        async with self.lock:
            await self._stop()

    async def embed(self, text):
        return (await self.embed_batch([text]))[0]

    async def embed_batch(self, texts):
        if not texts:
            return []
        if len(texts) > 32 or any(not isinstance(t, str) or not t.strip() or len(t) > 4096 for t in texts):
            raise ValueError("本地编码输入无效")
        async with self.lock:
            proc = self.process
            if proc is None:
                raise RuntimeError("本地模型未启动")
            try:
                async with asyncio.timeout(45):
                    proc.stdin.write((json.dumps(texts) + "\n").encode())
                    await proc.stdin.drain()
                    data = await proc.stdout.readexactly(4 * DIMENSION * len(texts))
                return np.frombuffer(data, dtype="<f4").reshape(len(texts), DIMENSION).tolist()
            except BaseException:
                await self._stop()
                raise

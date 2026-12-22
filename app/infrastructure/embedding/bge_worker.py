"""本地 BGE-M3 管道进程。与 HTTP 服务共用加载函数，无端口、无下载。"""
import hashlib
import json
import os
from pathlib import Path
import sys

DIMENSION = 1024
MAX_TOKENS = 8192


def load_model(path, device):
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
    from sentence_transformers import SentenceTransformer
    import torch

    torch.set_num_threads(4)
    model = SentenceTransformer(str(path), device=device, local_files_only=True, trust_remote_code=False)
    model.max_seq_length = MAX_TOKENS
    if model.get_sentence_embedding_dimension() != DIMENSION:
        raise RuntimeError("BGE-M3 维度错误")
    return model


def verify_files(path):
    # 防止本机缓存被替换后误用旧向量。只接受已核对的 BAAI 发布快照。
    manifest = (path / "download_manifest.json").read_bytes()
    digest = hashlib.sha256(manifest).hexdigest()
    if digest != "d867a511d12de2a0067451e49f43cc63a1d6c7dbd513f3050cf84d07515ac740":
        raise ValueError("BGE-M3 快照未核验")
    for row in json.loads(manifest)["files"]:
        with (path / row["file"]).open("rb") as file:
            check = hashlib.sha256()
            for block in iter(lambda: file.read(1024 * 1024), b""):
                check.update(block)
            if check.hexdigest() != row["sha256"]:
                raise ValueError("BGE-M3 文件指纹不一致")
    return digest


def main():
    import numpy as np
    from contextlib import redirect_stdout
    wire = sys.stdout.buffer
    with redirect_stdout(sys.stderr):
        path = Path(sys.argv[1])
        digest = verify_files(path)
        model = load_model(path, sys.argv[2])
        wire.write((digest + "\n").encode())
        wire.flush()
        for line in sys.stdin.buffer:
            texts = json.loads(line)
            if not 1 <= len(texts) <= 32 or any(
                    len(model.tokenizer.encode(t, truncation=False)) > MAX_TOKENS for t in texts):
                raise ValueError("本地编码输入超限")
            vectors = model.encode(texts, batch_size=16, normalize_embeddings=True,
                                   convert_to_numpy=True, show_progress_bar=False)
            if vectors.shape != (len(texts), DIMENSION) or not np.isfinite(vectors).all():
                raise ValueError("本地向量无效")
            wire.write(vectors.astype("<f4").tobytes())
            wire.flush()


if __name__ == "__main__":
    main()

"""离线登记已审查的选购解析器在合成对照上的输出，不提供动态执行外来源码的接口。"""
import hashlib
import json
from pathlib import Path

from app.application import shopping_task
from app.application.rsi_probes import measure


def snapshot():
    return {"parser_sha256": hashlib.sha256(Path(shopping_task.__file__).read_bytes()).hexdigest(),
            "observations": measure(shopping_task.prepare_task)}


if __name__ == "__main__":
    print(json.dumps(snapshot(), indent=2))

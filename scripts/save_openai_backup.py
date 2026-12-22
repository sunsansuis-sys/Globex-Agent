"""只更新项目 .env 的备用密钥和开关。无需启动应用或连接外部服务。"""
import getpass
import io
import os
from pathlib import Path
import re
import sys
import tempfile
import warnings

from dotenv import dotenv_values


def save(path: Path, key: str, enabled: bool) -> None:
    if path.resolve() != path.absolute() or path.stat().st_nlink != 1:
        raise ValueError("请检查 .env 文件路径。")
    raw = path.read_bytes()
    values = dotenv_values(stream=io.StringIO(raw.decode("utf-8-sig")), interpolate=False)
    if values.get("LLM_GATEWAY_BACKUP_URL") != "https://api.openai.com/v1" or (
        values.get("LLM_GATEWAY_BACKUP_MODEL") != "gpt-5.4-mini"
    ):
        raise ValueError("请先在 .env 核对 OpenAI 官方备用地址和型号。")
    if not re.fullmatch(r"sk-[A-Za-z0-9_-]{16,}", key) or key == values.get("LLM_API_KEY"):
        raise ValueError("请输入独立的 OpenAI API Key。")
    updated = raw
    for name, value in [(b"LLM_GATEWAY_BACKUP_API_KEY", key.encode("ascii")),
                        (b"LLM_GATEWAY_HA_ENABLED", b"1" if enabled else b"0")]:
        updated, count = re.subn(rb"(?m)^" + name + rb"=[^\r\n]*", name + b"=" + value, updated)
        if count != 1:
            raise ValueError("备用配置缺失或重复，请检查 .env。")
    # 不生成含密钥的历史备份，替换前确认用户没有并发修改文件。
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        tmp = Path(directory) / ".env"
        tmp.write_bytes(updated)
        if path.read_bytes() != raw:
            raise ValueError(".env 已被其他程序修改，请重试。")
        os.replace(tmp, path)


def main() -> None:
    if not sys.stdin.isatty():
        raise SystemExit("请在本机交互式终端运行。")
    print("密钥将以明文保存在项目 .env 中。此操作不会启动后端或请求模型。")
    warnings.simplefilter("error", getpass.GetPassWarning)
    key = getpass.getpass("请输入 OpenAI API Key（隐藏输入，留空取消） ").strip()
    if not key:
        return
    print("启用后，后续选购发生切换时会把本轮模型上下文发送给 OpenAI，可能产生费用。")
    choice = input("输入 1 保存并在下次启动时启用，输入 0 仅保存，回车取消 ").strip()
    if choice not in ("0", "1"):
        return
    try:
        save(Path(__file__).resolve().parents[1] / ".env", key, choice == "1")
    except (UnicodeError, OSError):
        raise SystemExit("文件读写失败，请检查 .env 的编码和权限。") from None
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    print("已保存。下次正常启动后端时启用。" if choice == "1" else "已保存，备用网关保持关闭。")


if __name__ == "__main__":
    main()

"""停写窗口中的本地数据快照。备份、还原均只写新目录，禁止自动切换线上版本。"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import time

from app.infrastructure.runtime_version import app_source_fingerprint


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _link(path):
    return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0)
                                     & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _inventory(root):
    files = {}
    def walk(directory):
        for p in directory.iterdir():
            if p.name.startswith("."):
                continue
            if _link(p):
                raise ValueError("数据目录中存在链接或重解析点")
            rel = p.relative_to(root)
            if p.is_dir():
                if rel.parts[0] in ("prompts", "sessions", "preferences", "conversations"):
                    walk(p)
                continue
            if not p.is_file():
                raise ValueError("不支持的文件类型")
            if (p.suffix in (".db",".sqlite",".sqlite3") or rel.as_posix()=="orders.json"
                    or rel.parts[0] in ("sessions","preferences","conversations") and p.suffix in (".json",".jsonl")):
                files[rel.as_posix()] = p
    walk(root)
    return files


def _db(path):
    return closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=2))


def _validate(path):
    if path.suffix in (".json",".jsonl"):
        with path.open(encoding="utf-8-sig") as f:
            if path.suffix==".json":
                json.load(f)
            else:
                for line in f:
                    if line.strip():
                        json.loads(line)
        return
    with _db(path) as db:
        if db.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]:
            raise ValueError("SQLite 完整性检查失败")
        for table, sql in (
            ("agui_runs", "SELECT 1 FROM agui_runs WHERE status='running' LIMIT 1"),
            ("automation_runs", "SELECT 1 FROM automation_runs WHERE status IN ('running','starting') LIMIT 1"),
        ):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                if db.execute(sql).fetchone():
                    raise ValueError("仍有运行中的任务，先停写并完成对账")


def _roots(source, output):
    src, dst = source.resolve(strict=True), output.resolve()
    if not src.is_dir() or dst.exists() or dst.is_relative_to(src) or _link(source):
        raise ValueError("源目录必须独立，目标必须是尚不存在的目录")
    return src,dst


def _stamp(files):
    paths = list(files.values())
    # SQLite 只读打开一个已完成检查点的 WAL 库时也可能留下空 WAL。
    # 仅比较有内容的日志。非空变空和新增写入仍会导致快照失效。
    for p in files.values():
        wal=Path(str(p)+"-wal")
        if wal.exists() and wal.stat().st_size:
            paths.append(wal)
    return {str(p):(p.stat().st_size,p.stat().st_mtime_ns) for p in paths}


def _copy(src,dst):
    dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with src.open("rb") as read, dst.open("xb") as write:
        while block:=read.read(1024*1024):
            write.write(block)
        write.flush()
        os.fsync(write.fileno())


def backup(source, output, *, quiesced=False):
    if not quiesced:
        raise ValueError("跨库备份需先停止 API、worker、调度及其他写入")
    source, output = _roots(source,output)
    files = _inventory(source)
    if not files:
        raise ValueError("未找到受支持的业务数据")
    before = _stamp(files)
    output.mkdir(mode=0o700)
    manifest = dict(schema=1,source=app_source_fingerprint(),created=int(time.time()),files={})
    for name, path in sorted(files.items()):
        target = output/"payload"/name
        if path.suffix in (".json",".jsonl"):
            _copy(path,target)
        else:
            target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            with _db(path) as db, closing(sqlite3.connect(target)) as copy:
                deadline=time.monotonic()+60
                def progress(*_):
                    if time.monotonic()>deadline:
                        raise TimeoutError("SQLite 快照超时")
                db.backup(copy,pages=256,progress=progress)
                copy.execute("PRAGMA journal_mode=DELETE").fetchall()
        _validate(target)
        manifest["files"][name]=digest(target)
    if before != _stamp(_inventory(source)):
        raise ValueError("备份期间源数据变化，快照无效")
    path=output/"manifest.json"
    with path.open("x",encoding="utf8") as f:
        json.dump(manifest,f,sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    return dict(manifest_sha256=digest(path),source=manifest["source"],count=len(files))


def restore(source, output, *, expected_digest, target_version):
    """固定可信清单摘要和目标版本，拒绝把新版本数据盲目交给旧代码。"""
    source,output=_roots(source,output)
    path=source/"manifest.json"
    payload=source/"payload"
    if _link(path) or _link(payload) or digest(path)!=expected_digest:
        raise ValueError("快照清单摘要或路径不符")
    manifest=json.loads(path.read_bytes())
    if manifest["schema"]!=1 or manifest["source"]!=target_version:
        raise ValueError("目标版本与快照不匹配")
    files=_inventory(payload)
    if not files or manifest["files"]!={k:digest(p) for k,p in files.items()}:
        raise ValueError("快照缺少文件或校验失败")
    # 路径来自本地白名单遍历，不按清单中的任意路径读写。
    output.mkdir(mode=0o700)
    for name,path in files.items():
        dst=output/name
        _copy(path,dst)
        if digest(dst)!=manifest["files"][name]:
            raise ValueError("还原校验失败")
        _validate(dst)
    return dict(restored=len(files),source=target_version,activated=False)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest="action",required=True)
    for action in ("backup","restore"):
        cmd=sub.add_parser(action)
        cmd.add_argument("--source",type=Path,required=True)
        cmd.add_argument("--output",type=Path,required=True)
        if action=="backup":
            cmd.add_argument("--quiesced",action="store_true",required=True)
        else:
            cmd.add_argument("--expected-digest",required=True)
            cmd.add_argument("--target-version",required=True)
    args=vars(parser.parse_args())
    fn=backup if args.pop("action")=="backup" else restore
    try:
        print(json.dumps(fn(**args)))
    except (sqlite3.Error,ValueError,OSError,KeyError,TypeError) as error:
        parser.exit(1,f"快照操作未完成 ({type(error).__name__})。不得启用未完成的目录。\n")


if __name__=="__main__":
    main()

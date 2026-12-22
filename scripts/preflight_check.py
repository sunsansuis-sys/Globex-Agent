"""上线前只读探测和 SQLite 写锁检查。不会发布、下单或重建索引。"""
import argparse
import asyncio
from contextlib import closing
import os
import sqlite3
from urllib.parse import urlsplit, urlunsplit
import httpx
from app.infrastructure.settings import load_settings
from scripts.bootstrap import SEEDS


def check_storage(config):
    root = config.data_dir
    if config.identity_mode != "hmac" or len(config.identity_hmac_secret or "") < 32 or not config.session_owner_binding:
        raise ValueError("请启用签名身份、至少 32 位密钥和会话归属")
    for name in ("accounts","capabilities","globex","ag_ui_runs"):
        path = root/(name+".db")
        if not path.is_file():
            raise ValueError("缺少 "+name+".db")
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=rw",uri=True,timeout=3)) as db:
            if db.execute("PRAGMA journal_mode").fetchone()[0].lower()!="wal":
                raise ValueError(name+" 不支持 WAL")
            db.execute("BEGIN IMMEDIATE")
            if name=="accounts" and not set(config.metrics_reader_buyers).intersection(
                    r[0] for r in db.execute("SELECT subject FROM accounts")):
                raise ValueError("缺少管理员")
            if name=="capabilities":
                ids={r[0] for r in db.execute("SELECT id FROM capabilities WHERE kind='skill' AND state='published' "
                                              "AND (json_extract(payload,'$.expires_at') IS NULL OR datetime(json_extract(payload,'$.expires_at'))>datetime('now'))")}
                if not ids.intersection(SEEDS):
                    raise ValueError("缺少已发布的种子 Skill")
            db.rollback()


async def check(production=True):
    s=load_settings(require_llm_key=False)
    failures=[]
    def record(name, reason):
        failures.append(name)
        print(name,"未通过",reason)
    if production:
        try:
            check_storage(s)
            print("身份与账本通过")
        except (ValueError,sqlite3.Error,OSError) as exc:
            record("身份与账本",str(exc) if isinstance(exc,ValueError) else type(exc).__name__)
    try:
        key=s.llm_api_key.strip()
        if len(key)<10 or any(v in key.lower() for v in ("example","changeme","your-key","placeholder","xxx","替换","真实密钥")):
            raise ValueError("密钥无效")
        if urlsplit(s.llm_base_url).scheme!="https":
            raise ValueError("云端网关必须使用 HTTPS")
        async with httpx.AsyncClient(timeout=10) as client:
            resp=await client.get(s.llm_base_url.rstrip("/")+"/models",headers={"Authorization":"Bearer "+key})
            if not isinstance(resp.raise_for_status().json()["data"],list):
                raise ValueError("模型目录无效")
        print("云端模型目录可达")
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        record("云端模型",type(exc).__name__)
    async with httpx.AsyncClient(timeout=8,trust_env=False) as client:
        try:
            url=urlsplit(s.embedding_base_url)
            health=(await client.get(urlunsplit((url.scheme,url.netloc,"/health","","")))).raise_for_status().json()
            if not (health["status"]=="ok" and health["model"]==s.embedding_model=="BAAI/bge-m3"
                    and health["dimensions"]==s.embedding_dim==1024 and os.getenv("GLOBEX_CATALOG_API")=="1"
                    and not s.local_catalog_model):
                raise ValueError("模型、维度或共享目录配置不符")
            print("BGE-M3 直连通过")
        except (httpx.HTTPError,KeyError,TypeError,ValueError) as exc:
            record("Embedding",type(exc).__name__)
        try:
            if not s.qdrant_url:
                raise ValueError("生产检查需要独立 Qdrant 服务")
            for name in (s.qdrant_collection,s.category_kb_collection):
                result=(await client.get(s.qdrant_url.rstrip("/")+"/collections/"+name)).raise_for_status().json()
                if result["result"]["config"]["params"]["vectors"]["size"]!=1024:
                    raise ValueError("维度不符")
            print("Qdrant 商品与知识库维度通过")
        except (httpx.HTTPError,KeyError,TypeError,ValueError) as exc:
            record("Qdrant",type(exc).__name__)
    return int(bool(failures))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development",action="store_true")
    raise SystemExit(asyncio.run(check(not parser.parse_args().development)))

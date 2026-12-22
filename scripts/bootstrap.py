"""在指定目录初始化账号与种子草稿。发布仅接受逐份签名报告。"""
import argparse
from contextlib import closing
import getpass
import os
from pathlib import Path
import secrets
import sqlite3

from app.infrastructure.accounts import Accounts
from app.infrastructure.capability_registry import CapabilityRegistry

SEEDS = {
    "cross-border-landed-cost": ("跨境含税到手价", "确认目的地、数量和币种。按商品、运费和税费分别列示，费用不全时标记未核实。"),
    "multi-item-kit": ("成套配齐", "按独立品类分别检索，逐项说明用途、库存和单价。按相同币种合计，缺项明确列出。"),
    "spec-comparison": ("核心参数横评", "核对同款规格编号和单位。只比较有证据的参数，缺失项标注未知。"),
    "gift-advisor": ("礼赠挑选", "先核实收礼需求、预算和到达时间，再比较实用性与配送限制，不猜测个人偏好。"),
    "shopping-budget": ("预算与库存核对", "按本轮金额、币种和件数区分单价与合计上限。重新核对库存，超预算或缺货时说明原因。"),
}


def bootstrap(root, passwords, reports=None):
    root.mkdir(parents=True, exist_ok=True)
    accounts = Accounts(root/"accounts.db")
    for name, subject in (("admin","ops-admin"), ("demo_buyer","demo-buyer")):
        with closing(sqlite3.connect(accounts.path)) as db:
            existing = db.execute("SELECT subject FROM accounts WHERE name=?", (name,)).fetchone()
        if existing:
            if existing[0] != subject:
                raise ValueError("同名账号已绑定其他主体，停止初始化")
            continue
        accounts.create(name, passwords(name), subject=subject, reset=True)
    registry = CapabilityRegistry(root/"capabilities.db")
    result = []
    for key, (title,body) in SEEDS.items():
        doc = dict(kind="skill",id=key,version="v1",title=title,description=title+"的核查步骤",body=body,
                   allowed_tools=["product_search_tool"],keywords=[title],
                   evidence=[dict(reference="scripts/bootstrap.py#"+key,summary="人工编写的只读选购模板")])
        item = registry.import_draft(doc, author="bootstrap")
        if reports and item["state"] in ("draft","reviewed"):
            if item["state"] == "draft":
                registry.review("skill",key,"v1",reviewer="ops-admin",evidence="初始化模板已人工核对")
            item = registry.publish("skill",key,"v1",publisher="ops-admin",evidence="核对正式报告",report=reports/key)
        result.append((key,item["state"],item["content_hash"]))
    for name in ("accounts", "capabilities"):
        with closing(sqlite3.connect(root/(name+".db"))) as db:
            db.execute("PRAGMA journal_mode=WAL")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir",type=Path,default=Path(os.getenv("DATA_DIR","data")))
    parser.add_argument("--approved-reports",type=Path,help="仅显式提供已人工批准的签名报告目录时发布")
    parser.add_argument("--show-new-secret",action="store_true",help="仅在本地终端显示新密钥，不写文件")
    args = parser.parse_args()
    def password(name):
        return os.getenv("BOOTSTRAP_"+name.upper()+"_PASSWORD") or getpass.getpass(name+" 初始密码（至少 10 位）")
    for row in bootstrap(args.data_dir,password,args.approved_reports):
        print(*row)
    print("IDENTITY_MODE=hmac\nSESSION_OWNER_BINDING=1")
    if args.show_new_secret:
        import sys
        if not sys.stdout.isatty():
            parser.error("禁止将密钥写入日志")
        print("IDENTITY_HMAC_SECRET="+secrets.token_urlsafe(48))
    else:
        print("IDENTITY_HMAC_SECRET=<复用现有密钥或用 --show-new-secret 在终端生成>")
    for field in ["METRICS_READER_BUYERS","RSI_REVIEWER_BUYERS","CAPABILITY_PUBLISHER_BUYERS"]:
        print(field+"=ops-admin")

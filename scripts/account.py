"""在可信主机为已有业务主体建立账号。权限仍由服务端各授权名单决定。"""
import argparse
from getpass import getpass
from pathlib import Path
from app.infrastructure.accounts import Accounts
from app.infrastructure.identity import buyer_identity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--name", required=True)
    parser.add_argument("--subject", required=True)
    args = parser.parse_args()
    password = getpass("初始密码（10 至 128 位）：")
    if getpass("确认初始密码：") != password:
        parser.error("两次密码不一致")
    Accounts(args.data_dir/"accounts.db").create(args.name,password,subject=buyer_identity(args.subject),reset=True)


if __name__ == "__main__":
    main()

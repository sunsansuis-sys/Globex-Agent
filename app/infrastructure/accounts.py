"""本地账号与可撤销的浏览器会话。登录名和业务主体独立，注册不能认领已有数据。"""
from contextlib import closing
import hashlib
import hmac
from pathlib import Path
import re
import secrets
import sqlite3
import time

TTL = 8 * 3600
NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{2,31}")
SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(
 name TEXT PRIMARY KEY, subject TEXT NOT NULL UNIQUE, salt BLOB NOT NULL,
 verifier BLOB NOT NULL, reset INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS logins(
 digest BLOB PRIMARY KEY, subject TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS account_sessions ON logins(subject);
CREATE TABLE IF NOT EXISTS storefront_preferences(
 subject TEXT PRIMARY KEY, locale TEXT NOT NULL, currency TEXT NOT NULL, destination TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS requests(bucket BLOB NOT NULL, at INTEGER NOT NULL);
"""


class InvalidLogin(Exception):
    pass


class Throttled(Exception):
    pass


def derive(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)


def digest(value):
    return hashlib.sha256(value.encode()).digest()


class Accounts:
    def __init__(self, path: Path):
        self.path = path
        with closing(sqlite3.connect(path)) as db:
            db.executescript(SCHEMA)

    def create(self, name, password, *, subject=None, reset=False):
        name = name.strip().lower()
        if not NAME.fullmatch(name) or not 10 <= len(password) <= 128 or not password.strip():
            raise ValueError("账号或密码格式不正确")
        salt = secrets.token_bytes(16)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO accounts VALUES(?,?,?,?,?)",
                       (name,subject or "shop-"+secrets.token_hex(16),salt,derive(password,salt),reset))

    def throttle(self, peer, name):
        now = int(time.time())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM requests WHERE at<=?",(now-300,))
            for key, limit in (("ip:"+peer,60),("name:"+name.lower().strip(),10)):
                bucket = digest(key)
                if db.execute("SELECT count(*) FROM requests WHERE bucket=?",(bucket,)).fetchone()[0]>=limit:
                    raise Throttled()
                db.execute("INSERT INTO requests VALUES(?,?)",(bucket,now))

    def login(self, name, password, previous):
        name = name.lower().strip()
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute("SELECT subject,salt,verifier FROM accounts WHERE name=?",(name,)).fetchone()
            result = derive(password, row[1] if row else bytes(16))
            if not row or not hmac.compare_digest(result,row[2]):
                raise InvalidLogin()
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM accounts WHERE name=? AND verifier=?",(name,result)).fetchone():
                raise InvalidLogin()
            now = int(time.time())
            db.execute("DELETE FROM logins WHERE expires<=? OR digest=?",(now,digest(previous)))
            return self._start(db,row[0])

    @staticmethod
    def _start(db, subject):
        token = secrets.token_urlsafe(32)
        db.execute("INSERT INTO logins VALUES(?,?,?)",(digest(token),subject,int(time.time())+TTL))
        return token

    def session(self, token):
        if not token:
            return None
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("""SELECT name,subject,reset,expires,locale,currency,destination FROM logins JOIN accounts USING(subject)
                LEFT JOIN storefront_preferences USING(subject)
                WHERE digest=? AND expires>?""",(digest(token),int(time.time()))).fetchone()
            return dict(row) if row else None

    def save_storefront(self, token, locale, currency, destination):
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute("""INSERT OR REPLACE INTO storefront_preferences(subject,locale,currency,destination)
                SELECT subject,?,?,? FROM logins JOIN accounts USING(subject)
                WHERE digest=? AND expires>? AND reset=0""",
                (locale,currency,destination,digest(token),int(time.time())))
            if row.rowcount != 1:
                raise InvalidLogin()

    def change(self, token, current, password):
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute("""SELECT subject,salt,verifier FROM logins JOIN accounts USING(subject)
                WHERE digest=? AND expires>?""",(digest(token),int(time.time()))).fetchone()
            if not row or not hmac.compare_digest(derive(current,row[1]),row[2]):
                raise InvalidLogin()
            if password == current or not password.strip() or not 10<=len(password)<=128:
                raise ValueError("请设置不同的新密码")
            salt = secrets.token_bytes(16)
            verifier = derive(password,salt)
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM logins WHERE digest=? AND expires>?",
                              (digest(token),int(time.time()))).fetchone():
                raise InvalidLogin()
            db.execute("UPDATE accounts SET salt=?,verifier=?,reset=0 WHERE subject=?",(salt,verifier,row[0]))
            db.execute("DELETE FROM logins WHERE subject=?",(row[0],))
            return self._start(db,row[0])

    def logout(self, token):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM logins WHERE digest=?",(digest(token),))


def binding(token):
    return "web."+digest("binding:"+token).hex()

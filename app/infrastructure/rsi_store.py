"""本地 RSI 报告投影与独立预审记录。不会加载模型或发布能力。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from app.application.critic import CODES
from app.application.cost_attribution import GROUPS, round_cost
from app.domain.critic import ROUTES
from app.domain.learning import digest
from app.domain.meta_optimization import REASONS
from app.domain.skill_optimization import RULES
from app.domain.trajectory import CATEGORIES, allowed
from app.infrastructure.capability_registry import now, parse_time
from app.infrastructure.rsi_schedule_store import ScheduleStore


LIMIT = 32
STATES = {"draft", "reviewed", "published", "revoked"}
REVIEW_REASONS = {"verified": "证据与改动一致", "coverage": "需要补充场景", "quality": "存在质量问题",
                  "cost": "需复查消耗与延迟", "safety": "存在安全疑虑"}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _json(path):
    return json.loads(path.read_bytes())


def _children(path):
    for item in path.iterdir():
        if item.is_dir() and not item.is_symlink() and item.resolve() == item:
            yield item


def _discover(root):
    if not root.is_dir():
        return []
    folders = []
    for group in _children(root):
        if (group/"plan.json").is_file():
            folders.append(group)
        else:
            folders.extend(d for d in _children(group) if (d/"plan.json").is_file())
    return sorted((f for f in folders if (f/"manifest.json").is_file()),
                  key=lambda f: f.stat().st_mtime_ns, reverse=True)


def run_identity(root, folder):
    path = folder/"manifest.json"
    if path.resolve() != path or path.stat().st_size > 512_000:
        raise ValueError("无效清单")
    return _sha(folder.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes())


def _points(folder):
    # 四类开发检索场景分别汇总，保持逐次请求账本在本地。
    dataset = defaultdict(list)
    for row in _json(folder/"results.json"):
        if row.get("execution") == "real_model" and row["group"] in GROUPS:
            dataset[row["group"], row["arm"]].append(row)
    points = []
    for group, name in GROUPS.items():
        point = {"label": name}
        for arm in ("baseline", "candidate"):
            rows = dataset[group, arm]
            if not rows:
                break
            samples = [u[k] for r in rows for u in r["usage"] for k in ("input_tokens","output_tokens")]
            times = sorted(r["elapsed_ms"] for r in rows)
            point[arm] = {"tokens": sum(samples) if samples and all(type(n) is int for n in samples) else None,
                          "p95_ms": times[math.ceil(.95*len(times))-1],
                          "passed": sum(r["passed"] for r in rows), "runs": len(rows)}
        else:
            points.append(point)
    return points


class RSIStore:
    def __init__(self, root, data_dir):
        self.root = Path(root).resolve()
        self.data = Path(data_dir).resolve()

    def _registry_state(self, doc, fingerprint):
        db = self.data/"capabilities.db"
        if not db.is_file():
            return "unregistered"
        try:
            with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True, timeout=1)) as conn:
                row = conn.execute("SELECT state,content_hash,payload FROM capabilities "
                                   "WHERE kind='skill' AND id=? AND version=?",
                                   (doc["id"], doc["version"])).fetchone()
            if not row:
                return "unregistered"
            state, stored, raw = row
            if stored != fingerprint or _sha(raw.encode()) != fingerprint:
                return "mismatch"
            if state == "published" and doc["expires_at"] and parse_time(doc["expires_at"]) <= now():
                return "expired"
            return state if state in STATES else "unknown"
        except (sqlite3.Error, ValueError, TypeError):
            return "unknown"

    def _review(self, run, fingerprint):
        path = self.data/"rsi_reviews.db"
        if not path.is_file():
            return None
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1)) as conn:
            row = conn.execute("SELECT decision,reason,created_at FROM reviews WHERE run=? AND candidate=?",
                               (run, fingerprint)).fetchone()
        if row:
            return {"decision": row[0], "reason": REVIEW_REASONS[row[1]], "at": row[2]}
        return None

    def _round(self, folder, item, run, selected):
        path = folder/f"round-{item['number']:02d}"
        counts = Counter()
        signals = Counter()
        failures = []
        if "critic_mode" in item:
            for row in _json(path/"critic/reviews.json"):
                category = row["primary"]
                if category not in CATEGORIES:
                    continue
                counts[category] += 1
                signals[category] += int(len(row["signals"]) > 1)
                if len(failures) < 200:
                    failures.append({"row": row["row"], "category": category, "control": row.get("control_row"),
                                     "route": allowed(row["route"], ROUTES),
                                     "codes": [allowed(e["code"], CODES) for e in row["signals"][:8]]})
        problems = [{"code": code, "name": CATEGORIES[code][0], "advice": CATEGORIES[code][1],
                     "count": n, "secondary": signals[code]} for code,n in counts.most_common()]
        public = {k:item.get(k) for k in ("number","decision","runs","source","trajectory_sha256","outcome",
                                         "routes","proposals","review_groups",
                                         "critic_mode","archived","candidate_sha256","version","checks")}
        if public["routes"]:
            public["routes"] = {k: n for k, n in public["routes"].items() if k in ROUTES}
        public.update(problems=problems, failures=failures, points=[], changes=[], review=None, state=None,
                      eligible=False, metrics=None, results=None)
        if "assessment" in item:
            assessment = item["assessment"]
            skill = path/"skill"
            doc = _json(skill/"candidate.json")
            fingerprint = item["candidate_sha256"]
            public["state"] = self._registry_state(doc, fingerprint)
            public["review"] = self._review(run, fingerprint)
            public["eligible"] = selected == {"round": item["number"], "sha256": fingerprint}
            detail = _json(skill/"summary.json")
            for key in item["checks"]:
                title, action, exception = RULES[key]
                section = f"【{title}】{action}\n例外处理　{exception}"
                if section in detail["changes"]:
                    public["changes"].append({"title": title, "action": action, "exception": exception,
                                              "pairs": sum(len(s["pairs"]) for s in detail["matches"][key])})
            if "metrics" in assessment and assessment["decision"] != "blocked":
                public["metrics"] = assessment["metrics"]
                public["results"] = {"wins": assessment["wins"], "losses": assessment["losses"]}
                public["points"] = _points(skill/"evaluation")
        return public

    def _project(self, folder, run):
        # 使用与命令行相同的断言及重放，不信任单个汇总文件或浏览器提供的状态。
        from scripts.meta_optimizer import verify, code_hashes, files
        manifest = _json(folder/"manifest.json")
        current = code_hashes()
        if manifest["code"] != current:
            # 历史代码不可重放。只列举经过白名单映射的摘要，不返回可操作的候选或审核状态。
            if (manifest["schema_version"] != "meta-optimizer-v1" or manifest["diagnostic_only"] is not True
                    or not isinstance(manifest["code"], dict) or not manifest["code"]
                    or not all(re.fullmatch("[a-f0-9]{64}", v) for v in manifest["code"].values())
                    or manifest["files"] != files(folder)):
                raise ValueError("历史归档损坏")
            summary = _json(folder/"summary.json")
            plan = _json(folder/"plan.json")
            if (summary["plan"] != plan or plan["evaluate"] not in (None, "smoke", "dev")
                    or not 1 <= len(summary["rounds"]) <= plan["max_rounds"] <= 5):
                raise ValueError("历史计划不符")
            rounds = []
            for i, item in enumerate(summary["rounds"], 1):
                if item["number"] != i or type(item["runs"]) is not int:
                    raise ValueError("历史轮次不符")
                safe = dict(number=i, runs=item["runs"], decision=summary["decision"])
                row = self._round(folder, safe, run, None)
                if re.fullmatch("[a-zA-Z0-9_.-]{1,40}", item.get("version") or ""):
                    row["version"] = item["version"]
                rounds.append(row)
            if run_identity(self.root, folder) != run:
                raise ValueError("归档变化")
            decision = summary["decision"]
            return dict(id=run, time=int((folder/"manifest.json").stat().st_mtime * 1000),
                        historical_source=True, decision=decision, label=REASONS[decision][0],
                        advice="历史代码版本，仅供查阅，需使用当前源码重新提炼。", profile=plan["evaluate"] or "offline",
                        maxRounds=plan["max_rounds"], baseline=None, provided=False, rounds=rounds)
        result = asyncio.run(verify(folder))
        decision = result["decision"]
        rounds = [self._round(folder, r, run, result["selected_for_review"]) for r in result["rounds"]]
        files = _json(folder/"manifest.json")["files"]
        for row, item in zip(rounds, result["rounds"]):
            cost = round_cost(folder, item, files)
            if cost["agents"]:
                row["cost"] = cost
        receipt = (folder/"round-01/trajectory/manifest.json").read_bytes()
        if _sha(receipt) != rounds[0]["trajectory_sha256"] or run_identity(self.root, folder) != run:
            raise ValueError("读取期间证据有变化")
        source = digest(json.loads(receipt)["inputs"])
        return {"id": run, "time": int((folder/"manifest.json").stat().st_mtime * 1000),
                "source": source, "task": digest([source, result["plan"]]),
                "decision": decision, "label": REASONS[decision][0], "advice": REASONS[decision][1],
                "profile": result["plan"]["evaluate"] or "offline", "maxRounds": result["plan"]["max_rounds"],
                "baseline": result["baseline_sha256"], "provided": bool(result["plan"]["baseline_sha256"]),
                "rounds": rounds}

    def dashboard(self):
        folders = _discover(self.root)
        runs, skipped = [], 0
        for folder in folders[:LIMIT]:
            try:
                runs.append(self._project(folder, run_identity(self.root, folder)))
            except (ValueError, OSError, KeyError, TypeError, IndexError, AttributeError,
                    RecursionError, OverflowError, sqlite3.Error):
                skipped += 1
        result = {"runs": runs, "skipped": skipped, "older": max(0, len(folders)-LIMIT)}
        try:
            schedule = ScheduleStore(self.data).status(verified={run["id"]: run for run in runs if not run.get("historical_source")})
            if schedule:
                result["schedule"] = schedule
        except (sqlite3.Error, ValueError, KeyError, OSError, TypeError):
            result["schedule"] = {"unavailable": True}
        return result

    def documents(self, run, number, baseline, candidate):

        for folder in _discover(self.root)[:LIMIT]:
            try:
                identity = run_identity(self.root, folder)
            except (ValueError, OSError):
                continue
            if identity != run:
                continue
            result = self._project(folder, run)
            row = result["rounds"][number-1]
            if (result["profile"] != "offline" or row["decision"] != "draft" or row["number"] != number
                    or row["candidate_sha256"] != candidate or result["baseline"] != baseline):
                raise ValueError("草稿不匹配")
            skill = folder/f"round-{number:02d}"/"skill"
            docs = {arm: _json(skill/f"{arm}.json") for arm in ("baseline", "candidate")}
            if (digest(docs["candidate"]) != candidate or digest(docs["baseline"]) != baseline
                    or run_identity(self.root, folder) != run):
                raise ValueError("版本内容已变化")
            return docs, row["checks"]
        raise ValueError("未找到可复核的运行")

    def compare_draft(self, run, number, baseline, candidate):
        from app.application.rsi_draft_pair import compare
        docs, checks = self.documents(run, number, baseline, candidate)
        report = asyncio.run(compare(docs, checks))
        return dict(run=run, number=number, baseline=baseline, candidate=candidate, **report)

    def review(self, run, fingerprint, reason, actor):
        # 只接受已重放通过、明确选中且未发布的开发候选。存档意见不改变能力版本状态。
        if reason not in REVIEW_REASONS or not actor:
            raise ValueError("无效预审信息")
        for folder in _discover(self.root)[:LIMIT]:
            try:
                identity = run_identity(self.root, folder)
            except (ValueError, OSError):
                continue
            if identity != run:
                continue
            result = self._project(folder, run)
            candidate = result["rounds"][-1]
            if (result["decision"] != "review_candidate" or result["profile"] != "dev"
                    or not candidate["eligible"] or candidate["candidate_sha256"] != fingerprint
                    or candidate["state"] not in {"unregistered", "draft"} or candidate["review"]):
                raise ValueError("候选不可预审")
            decision = "accept" if reason == "verified" else "return"
            self.data.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.data/"rsi_reviews.db")) as conn, conn:
                conn.execute("CREATE TABLE IF NOT EXISTS reviews(run TEXT, candidate TEXT, decision TEXT, "
                             "reason TEXT, actor TEXT, created_at TEXT, PRIMARY KEY(run,candidate))")
                conn.execute("INSERT INTO reviews VALUES(?,?,?,?,?,?)", (
                    run, fingerprint, decision, reason, actor, datetime.now(timezone.utc).isoformat()))
            return self._review(run, fingerprint)
        raise ValueError("未找到对应运行")

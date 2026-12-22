"""只读导入已落盘的评测结果或 AG-UI 终态快照，不初始化应用或模型。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from app.domain.trajectory import allowed


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_evaluation(manifest: Path):
    fingerprints = {}

    def read(name):
        path = manifest.parent / name
        if path.resolve().parent != manifest.parent.resolve():
            raise ValueError("评测文件超出报告目录")
        data = path.read_bytes()
        fingerprints[name] = digest(data)
        return json.loads(data)

    if manifest.name != "manifest.json":
        raise ValueError("请指定评测目录中的 manifest.json")
    meta, suite, rows = read("manifest.json"), read("suite.json"), read("results.json")
    harness = meta.get("schema_version") == "harness-eval-v1"
    if harness and suite.get("schema_version") == "harness-eval-v1":
        cases = read("cases.json")
        selected, arms = meta["cases"], meta["strategies"]
        if not arms or len(set(arms)) != len(arms):
            raise ValueError("策略清单无效")
    elif not harness and suite.get("schema_version") == "skill-eval-v2" and meta["mode"] in {"contracts", "model"}:
        cases = suite["cases"]
        selected, arms = meta["selected_ids"], ["baseline", "candidate"]
    else:
        raise ValueError("仅支持 Harness v1 与 Skill v2 已执行的报告")
    if meta["status"] not in {"completed", "blocked", "failed", "interrupted", "cancelled"}:
        raise ValueError("请等待评测结束后再分析")
    by_id = {c["id"]: c for c in cases}
    if (not isinstance(rows, list) or not rows or len(by_id) != len(cases)
            or not selected or len(set(selected)) != len(selected) or not set(selected) <= by_id.keys()):
        raise ValueError("无可分析的结果或场景清单无效")
    repeats = meta["repetitions"]
    if type(repeats) is not int or repeats < 1:
        raise ValueError("重复次数无效")
    contracts = set() if harness else {i for i in selected if by_id[i]["adapter"] in {"safety", "lifecycle"}}
    models = set(selected) - contracts if harness or meta["mode"] == "model" else set()
    seen = set()
    records = []
    for n, row in enumerate(rows, 1):
        i = row["case_id"]
        if i in contracts and row.get("execution") == "production_sqlite_contract":
            arm, repeat = "contract", None
        elif i in models and (harness or row.get("execution") == "real_model"):
            arm, repeat = row["strategy" if harness else "arm"], row["repetition"]
            if arm not in arms or type(repeat) is not int or not 0 <= repeat < repeats:
                raise ValueError("策略或重复编号超出计划")
        else:
            raise ValueError("结果与所选场景或执行模式不匹配")
        key = i, arm, repeat
        if key in seen or type(row["passed"]) is not bool:
            raise ValueError("评测行重复或通过标记无效")
        seen.add(key)
        label = allowed(arm, {"contract", "baseline", "candidate", "current", "current_cp", "candidate_cp", "skill_append"},
                        "other")
        records.append((n, by_id[i], row, label, repeat))
    # 保留失败轨迹供诊断，转档不能把明确不稳定或未确认的评测变成可提炼的输入。
    status = meta["status"] if meta.get("source_stable", True) is True else "unstable"
    info = {"source": "harness" if harness else "skill", "fingerprints": fingerprints,
            "profile": allowed(meta["profile"], {"smoke", "dev", "release", "diagnostic", "all", "holdout"}),
            "source_status": status, "selected_cases": len(selected),
            "executed_cases": len({i for i, _, _ in seen}),
            "planned_runs": len(contracts) + len(models) * len(arms) * repeats}
    return info, records


def read_journal(path: Path, *, buyer_id: str, run_id=None, limit=100):
    if not buyer_id or not buyer_id.strip() or not 1 <= limit <= 1000:
        raise ValueError("请指定买家和 1 至 1000 之间的读取上限")
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        # 不读取输入、会话历史或投影正文。只提取审批数量及本轮事件的有限字段。
        runs = db.execute("""
            SELECT run_id,status,last_seq,created_at,updated_at,
                   json_array_length(projection_json,'$.state.toolApprovals') AS pending
            FROM agui_runs WHERE buyer_id=? AND status IN ('completed','error','interrupted','stopped')
            AND (? IS NULL OR run_id=?) ORDER BY updated_at DESC,run_id LIMIT ?
        """, (buyer_id, run_id, run_id, limit)).fetchall()
        if not runs:
            raise ValueError("当前筛选没有已结束的运行")
        fingerprint = hashlib.sha256()
        for n, run in enumerate(runs, 1):
            fingerprint.update(json.dumps(list(run)).encode())
            events = []
            for seq, raw in db.execute("SELECT seq,event_json FROM agui_events WHERE run_id=? ORDER BY seq",
                                       (run["run_id"],)):
                fingerprint.update(f"{seq}:{digest(raw.encode())}".encode())
                if type(seq) is not int:
                    events.append((0, {}))
                    break
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    event = None
                if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                    events.append((seq, {}))
                    continue
                # 文本增量和状态快照也参与序号校验，不在内存中保留其内容。
                item = {k: event[k] for k in ("type", "code", "name", "toolCallId", "toolCallName", "runId") if k in event}
                value = event.get("value")
                if isinstance(value, dict):
                    item.update(value={k: value[k] for k in ("kind", "runId", "toolCallId", "toolName", "agent",
                                                            "startedAt", "finishedAt", "status") if k in value})
                events.append((seq, item))
            yield n, run, events, fingerprint.hexdigest()

"""同一冻结实验内的配对历史。只接收已复核的矩阵，不跨实验推断因果或确认收益。"""
from __future__ import annotations


class ImprovementHistory:
    def __init__(self):
        self.rounds = []
        self._keys = None
        self._observed = set()
        self._previous = set()
        self._first_fixes = set()
        self._wins = set()
        self._costs = []
        self._stagnant = 0

    def observe(self, pairs, metrics, calls):
        keys, baseline, candidate = set(), set(), set()
        for pair in pairs:
            key = pair["case"], pair["repeat"]
            if key in keys or any(type(pair[arm]) is not bool for arm in ("baseline", "candidate")):
                raise ValueError("改进历史出现重复配对或无效结果")
            keys.add(key)
            if pair["baseline"]:
                baseline.add(key)
            if pair["candidate"]:
                candidate.add(key)
        if not keys or self._keys is not None and keys != self._keys:
            raise ValueError("不同配对集合不能合并统计")
        base, trial = metrics["baseline"], metrics["candidate"]
        if any(m["runs"] != len(keys) or m["passed"] != len(passed)
               for m, passed in ((base, baseline), (trial, candidate))):
            raise ValueError("配对历史与通过率不符")

        # 历史覆盖包含之前任一臂通过过的配对，能识别本轮两臂同时失效的情况。
        wins, losses = candidate - baseline, baseline - candidate
        new = wins - self._observed
        restored = (candidate & self._observed) - self._previous
        missing = self._observed - candidate
        hidden = missing - baseline
        tokens = base["tokens"] + trial["tokens"]
        saved = base["tokens"] - trial["tokens"]
        faster = base["p95_ms"] - trial["p95_ms"]
        overhead = saved < 0 or faster < 0
        # 同一覆盖下资源消耗已被旧候选同时达到或超越时，不反复登记为效率进展。
        dominated = any(passed >= candidate and t <= trial["tokens"] and ms <= trial["p95_ms"]
                        for passed, t, ms in self._costs)
        if losses or missing:
            state = "regression"
        elif overhead:
            state = "overhead"
        elif new:
            state = "discovery"
        elif restored:
            state = "restored"
        elif not dominated and (saved > 0 or faster > 0):
            state = "efficiency"
        else:
            state = "stagnant"
        stalled = state == "stagnant" or (state == "overhead" and not new and not restored)
        self._stagnant = self._stagnant + 1 if stalled else 0
        # 同一场景有多个重复号。配对数用于对账，场景数用于避免把重复号当作独立发现。
        previous_passed = len(self._previous) if self.rounds else len(baseline)
        new_cases = {case for case, _ in new} - {case for case, _ in self._first_fixes}
        self._first_fixes.update(new)
        row = dict(number=len(self.rounds)+1, pairs=len(keys), wins=len(wins), losses=len(losses),
                   quality_pp=round((len(wins)-len(losses))*100/len(keys), 4),
                   change_pp=round((len(candidate)-previous_passed)*100/len(keys), 4),
                   new=len(new), new_cases=len(new_cases), repeated=len(wins & self._wins), known=len(wins-new-self._wins),
                   restored=len(restored),
                   protected=len(self._observed), missing=len(missing), hidden=len(hidden),
                   retained=len(self._observed)-len(missing), active=len(self._first_fixes & candidate),
                   discovered=len(self._first_fixes), tokens=tokens, calls=calls, saved_tokens=saved,
                   saved_ms=round(faster,4), state=state, stagnant=self._stagnant,
                   tokens_per_new=round(tokens/len(new),2) if new and not (losses or missing) else None)
        self._observed.update(baseline | candidate)
        self._wins.update(wins)
        self._keys, self._previous = keys, candidate
        self._costs.append((candidate, trial["tokens"], trial["p95_ms"]))
        self.rounds.append(row)
        return row

    def stop_reason(self, *, stop_on_regression=False, max_stagnant=None):
        if max_stagnant is not None and (type(max_stagnant) is not int or max_stagnant < 1):
            raise ValueError("连续无进展代数必须为正整数")
        if stop_on_regression and self.rounds and self.rounds[-1]["state"] == "regression":
            return "regression"
        if max_stagnant is not None and self._stagnant >= max_stagnant:
            return "stagnant"
        return None

    def summary(self):
        active = len(self._first_fixes & self._previous)
        tokens = sum(row["tokens"] for row in self.rounds)
        return dict(rounds=list(self.rounds), discovered=len(self._first_fixes), active=active,
                    discovered_cases=len({case for case, _ in self._first_fixes}),
                    tokens=tokens, calls=sum(row["calls"] for row in self.rounds),
                    tokens_per_active=round(tokens/active,2) if active else None,
                    stagnant=self._stagnant, benefit_confirmed=False, published=False)

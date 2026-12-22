"""仅对指标窗口内的标量明细去除重复字典键。按需恢复对外格式。"""
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PackedRows:
    columns: tuple
    values: tuple

    @classmethod
    def pack(cls, rows):
        if not rows:
            return rows
        columns = tuple(dict.fromkeys(key for row in rows for key in row))
        # span=None 是合法值。省略的可选字段必须与显式空值区分。
        return cls(columns, tuple(row.get(key, ...) for row in rows for key in columns))

    def expand(self):
        width = len(self.columns)
        return [{k:v for k,v in zip(self.columns,self.values[i:i+width]) if v is not ...}
                for i in range(0,len(self.values),width)]


def compact(report):
    report["timeline"] = PackedRows.pack(report["timeline"])
    path = report["critical_path"]
    path["segments"] = PackedRows.pack(path["segments"])


def expand_path(path):
    segments = path.get("segments")
    if isinstance(segments, PackedRows):
        return {**path, "segments": segments.expand()}
    return path


def expand(report):
    if not isinstance(report.get("timeline"), PackedRows) and not isinstance(report.get("critical_path", {}).get("segments"), PackedRows):
        return report
    timeline = report["timeline"]
    return {**report, "timeline": timeline.expand() if isinstance(timeline, PackedRows) else timeline,
            "critical_path": expand_path(report["critical_path"])}

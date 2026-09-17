"""CLI-only presentation of Hub data; never executes dataset-specific code."""

import json
import unicodedata


def _text(value):
    return "".join(c if c.isprintable() else " " for c in str(value))


def _width(text):
    return sum(
        0
        if unicodedata.combining(c)
        else 2
        if unicodedata.east_asian_width(c) in "WF"
        else 1
        for c in text
    )


def format_dataset_list(page, identity=None):
    lines = [f"数据集：{_text(identity)}" if identity else "可访问的数据版本", ""]
    rows = [["数据集", "版本", "划分", "子集", "样本数"]]
    for item in page["datasets"]:
        data = item["dataset"]
        rows.append(
            [_text(data[k] or "—") for k in ("id", "revision", "split", "subset")]
            + [str(item["sample_count"])]
        )
    if len(rows) == 1:
        lines.append("当前查询没有数据。可检查搜索词、分页位置或访问权限。")
    else:
        widths = [max(_width(row[i]) for row in rows) for i in range(5)]
        lines.extend(
            "  ".join(
                value + " " * (widths[i] - _width(value)) for i, value in enumerate(row)
            ).rstrip()
            for row in rows
        )
    if "next_offset" in page:
        lines.append(f"\n下一页：沿用当前查询参数，加 --offset {page['next_offset']}。")
    if "packages" in page:
        lines.append("\n额外查询的代码包（不表示与数据自动绑定或兼容）：")
        lines.extend(
            f"  {_text(p['id'])}  {_text(p['version'])}"
            for p in page["packages"]["releases"]
        )
        if not page["packages"]["releases"]:
            lines.append("  当前查询没有代码版本。")
        if "next_offset" in page["packages"]:
            lines.append(
                f"  代码版本下一页：--offset {page['packages']['next_offset']}"
            )
    return "\n".join(lines)


def _value(value, indent=2, full=False):
    prefix = " " * indent
    if isinstance(value, dict):
        if not value:
            return [prefix + "{}"]
        lines = []
        for key, child in value.items():
            lines.append(prefix + _text(key) + ":")
            lines.extend(_value(child, indent + 2, full))
        return lines
    if isinstance(value, list):
        if not value:
            return [prefix + "[]"]
        lines = []
        for i, child in enumerate(value):
            lines.append(prefix + f"[{i}]")
            lines.extend(_value(child, indent + 2, full))
        return lines
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if not full and len(text) > 500:
        text = text[:500] + "…（已截短；--full 查看完整内容）"
    return [prefix + _text(line) for line in text.splitlines()] or [prefix + '""']


def format_sample(row, *, full=False):
    task = row["task"]
    lines = [f"样本：{_text(task['sample_id'])}", "任务输入："]
    lines.extend(_value(task["input"]["data"], full=full))
    if "private_data" in row:
        lines.append("评分材料：")
        lines.extend(_value(row["private_data"]["data"], full=full))
    return "\n".join(lines) + "\n"

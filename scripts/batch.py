#!/usr/bin/env python3
"""多平台合批更新：小更新合成一个初译包和一个复核包，准备与收尾各用一条命令完成。

用法:
  python3 scripts/batch.py prepare [ios android ...]  # 下载英文、备份并导出，默认检查全部平台
  python3 scripts/batch.py review [--full]            # 初译写出 reply.json 后运行：校验并导出 review.json
  python3 scripts/batch.py finish [--preview]         # 复核写出 review-patch.json 后运行：合并、打包、上传并核验

文件位于 work/batch/。屏幕只显示数量与异常，各步骤的完整输出写入 batch.log。
"""
from __future__ import annotations
import argparse
from collections import Counter
import contextlib
import json
from pathlib import Path
import tempfile
import traceback

import build_strings
import diff_report
import export_for_ai
import import_from_ai
import merge_parts
import normalize
import prepare_update
import upload
from _common import PLATFORMS, ROOT, fetch_export, parse_resource, platform_dirs, resource_suffix

BATCH = ROOT / "work" / "batch"
STATE = BATCH / "state.json"
LOG = BATCH / "batch.log"
# 合批包的初译组数上限，装不下的平台按分片流程单独处理
MAX_UNITS = 300

PROMPT_COMPACT = """# 多平台合批初译

输入 `work/batch/compact.json`，输出 `work/batch/reply.json`。`k` 与 `context` 的平台前缀（如 `ios:`）表示所属客户端，按 key 覆写时保留前缀。同一功能在各平台的译名保持一致。

写完后运行 `python3 scripts/batch.py review`，按提示修正 `reply.json` 并重跑，直到校验通过。最后只回报校验结果和仍存疑的条目，不要复述译文。

"""
PROMPT_REVIEW = """# 多平台合批复核

输入 `work/batch/review.json`，输出 `work/batch/review-patch.json`。`k` 的平台前缀（如 `ios:`）表示所属客户端，按 key 修正时保留前缀。同一功能在各平台的译名应当一致。

最后只回报修正数量、修正原因和仍存疑的条目。

"""


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def work_dir(platform: str) -> Path:
    return platform_dirs(platform)["work"]


def quiet(label: str, func, *args, **kwargs):
    """执行子步骤并把输出写入日志；失败时只显示原因和该步骤最后几行输出。"""
    with LOG.open("a", encoding="utf-8", buffering=1) as log:
        log.write(f"\n## {label}\n")
        start = log.tell()
        try:
            with contextlib.redirect_stdout(log):
                return func(*args, **kwargs)
        except SystemExit as error:
            reason = error.code if isinstance(error.code, str) else ""
        except Exception as error:
            reason = f"{type(error).__name__}: {error}"
            log.write(traceback.format_exc())
    with LOG.open(encoding="utf-8") as log:
        log.seek(start)
        tail = "" if reason else "".join(log.readlines()[-8:])
    raise SystemExit(f"{label} 失败：{reason}{tail}\n完整输出 → {LOG.relative_to(ROOT)}")


def write_prompt(source: Path, target: Path, preface: str) -> None:
    target.write_text(preface + source.read_text(encoding="utf-8").replace(".partNN", ""), encoding="utf-8")


def build_compact(platforms: list[str]) -> int:
    """把各平台的紧凑分片合成一个包，相同英文与旧译的条目跨平台聚合。"""
    groups: dict[tuple, dict] = {}
    context: dict[str, dict] = {}
    for platform in platforms:
        work = work_dir(platform)
        for meta_path in sorted(work.glob("compact.part*.meta.json")):
            part = meta_path.name.split(".")[1]
            for prefix, neighbors in read(work / f"compact.{part}.json").get("context", {}).items():
                context[f"{platform}:{prefix}"] = neighbors
            for cid, item in read(meta_path)["items"].items():
                signature = tuple(item.get(name) for name in ("en", "one_en", "previous_en", "previous_zh"))
                group = groups.setdefault(signature, {**item, "candidates": [], "members": [], "plural": False})
                known = {c["zh"] for c in group["candidates"]}
                group["candidates"] += [c for c in item["candidates"] if c["zh"] not in known]
                for member in item["members"]:
                    key = f"{platform}:{member['key']}"
                    group["members"].append({"key": key, "keys": [key], "route": [platform, part, cid]})
                    group["plural"] |= len(member["keys"]) > 1
    items = {f"{i:03d}": group for i, group in enumerate(groups.values(), 1)}
    payload = {"platforms": platforms, "count": len(items), "context": context, "items": {
        cid: export_for_ai.compact_item([m["key"] for m in group["members"]], group, group["plural"])
        for cid, group in items.items()
    }}
    (BATCH / "compact.json").write_text(export_for_ai.dump_compact_json(payload), encoding="utf-8")
    write(BATCH / "compact.meta.json", {"items": items})
    write_prompt(work_dir(platforms[0]) / "PROMPT.deep.md", BATCH / "PROMPT.md", PROMPT_COMPACT)
    return len(items)


def prepare(platforms: list[str]) -> None:
    if STATE.exists():
        state = read(STATE)
        waiting = [p for p in state["platforms"] if p not in state["uploaded"]]
        if waiting:
            raise SystemExit(f"上一批的 {'、'.join(waiting)} 尚未上传，先运行 batch.py finish；确定放弃时删除 {STATE.relative_to(ROOT)}。")
    unmerged = [p for p in platforms if not (work_dir(p) / "translated.json").exists()]
    if unmerged:
        raise SystemExit(f"{'、'.join(unmerged)} 没有 translated.json，先完成上一轮合并。")

    BATCH.mkdir(exist_ok=True)
    for stale in BATCH.iterdir():
        stale.unlink()
    units: dict[str, int] = {}
    with tempfile.TemporaryDirectory() as tmp:
        downloads: dict[str, Path] = {}
        for platform in platforms:
            name, content = quiet(f"下载 {platform} 英文", fetch_export, "en", platform)
            current = {key: entry["en"] for key, entry in read(work_dir(platform) / "merged.json").items()}
            if parse_resource(content.decode("utf-8-sig"), platform) == current:
                print(f"{platform}：英文没有变化（{name}）")
                continue
            downloads[platform] = Path(tmp) / name
            downloads[platform].write_bytes(content)
        for platform, path in downloads.items():
            quiet(f"准备 {platform}", prepare_update.main, platform, path)
            # 解析结果已保存为 JSON，原文件按清理规则立即删除
            (platform_dirs(platform)["raw"] / f"en{resource_suffix(platform)}").unlink()
            manifest = read(work_dir(platform) / "update.json")
            units[platform] = read(work_dir(platform) / "compact-manifest.json")["compact_units"]
            print(f"{platform}：新增 {len(manifest['added'])}，英文变化 {len(manifest['changed'])}，"
                  f"移除 {len(manifest['removed'])}，待译 {units[platform]} 组")
    if not units:
        return

    batched: list[str] = []
    total = 0
    for platform in sorted(units, key=units.get):
        if units[platform] and total + units[platform] <= MAX_UNITS:
            batched.append(platform)
            total += units[platform]
    others = [p for p in units if p not in batched]
    write(STATE, {"platforms": batched + others, "batched": batched, "uploaded": {}})
    if batched:
        count = build_compact(batched)
        print(f"合批 {'、'.join(batched)}：跨平台聚合后 {count} 组 → work/batch/compact.json，指令 work/batch/PROMPT.md")
    for platform in others:
        if units[platform]:
            manifest = read(work_dir(platform) / "compact-manifest.json")
            print(f"{platform} 装不进合批包，按分片流程处理：fast={manifest['fast_parts']} deep={manifest['deep_parts']}")
        else:
            print(f"{platform} 没有待译条目，可直接收尾")


def review(full: bool) -> None:
    batched = read(STATE)["batched"]
    meta = read(BATCH / "compact.meta.json")
    expanded, problems = import_from_ai.expand_compact(meta, read(BATCH / "reply.json"))
    members = [(item["en"], member) for item in meta["items"].values() for member in item["members"]]
    problems = problems or import_from_ai.validate({m["key"]: {"en": en} for en, m in members}, expanded)
    if problems:
        details = "\n".join(json.dumps(p, ensure_ascii=False) for p in problems[:20])
        raise SystemExit(f"reply.json 有 {len(problems)} 个问题：\n{details}")

    replies: dict[tuple[str, str], dict] = {}
    for _, member in members:
        platform, part, cid = member["route"]
        entry = expanded[member["key"]]
        replies.setdefault((platform, part), {}).setdefault(cid, {})[member["key"].removeprefix(f"{platform}:")] = [
            entry["final"], entry["source"], entry.get("note", "")]
    for (platform, part), reply in replies.items():
        write(work_dir(platform) / f"reply.{part}.json", reply)
        quiet(f"校验 {platform} {part}", import_from_ai.main, platform, None, int(part.removeprefix("part")))

    groups: dict[tuple, dict] = {}
    skipped_swaps: Counter[str] = Counter()
    skipped_adopt = 0
    for platform in batched:
        quiet(f"导出 {platform} 复核包", export_for_ai.export_review, platform, full=full)
        work = work_dir(platform)
        plan = read(work / "review-plan.json")
        skipped_swaps.update(plan["skipped_swaps"])
        skipped_adopt += plan["skipped_fast_adopt"]
        for meta_path in sorted(work.glob("review.part*.meta.json")):
            part = meta_path.name.split(".")[1]
            for rid, item in read(meta_path)["items"].items():
                signature = (*(item.get(name) for name in (
                    "en", "zh", "source", "one_en", "previous_en", "previous_zh", "note")), *item["flags"])
                group = groups.setdefault(signature, {**item, "targets": {}})
                for target in item["targets"]:
                    group["targets"][f"{platform}:{target['rep_key']}"] = [platform, part, rid]
    queue = sorted(groups.values(), key=lambda group: not group["flags"])
    items = {f"R{i:03d}": group for i, group in enumerate(queue, 1)}
    payload = {"platforms": batched, "count": len(items), "skipped_swaps": skipped_swaps, "items": {
        rid: export_for_ai.review_item(list(group["targets"]), group) for rid, group in items.items()
    }}
    (BATCH / "review.json").write_text(export_for_ai.dump_compact_json(payload), encoding="utf-8")
    write(BATCH / "review.meta.json", {"items": items})
    write_prompt(work_dir(batched[0]) / "PROMPT.review.md", BATCH / "PROMPT.review.md", PROMPT_REVIEW)
    patch = BATCH / "review-patch.json"
    patch.unlink(missing_ok=True)
    print(f"初译校验通过：{len(meta['items'])} 组。免复核：精确复用 {skipped_adopt} 组，固定换词 {skipped_swaps.total()} 组")
    if items:
        flagged = sum(bool(group["flags"]) for group in queue)
        print(f"待复核 {len(items)} 组（带提示 {flagged} 组）→ work/batch/review.json，指令 work/batch/PROMPT.review.md")
    else:
        write(patch, {})
        print("没有需要复核的条目，可直接收尾")


def apply_patch(platforms: list[str]) -> None:
    """把合批补丁拆回各平台分片并应用。"""
    meta_path, patch_path = BATCH / "review.meta.json", BATCH / "review-patch.json"
    if not patch_path.exists():
        raise SystemExit("缺少 work/batch/review-patch.json，先完成复核。")
    if (BATCH / "reply.json").stat().st_mtime_ns > meta_path.stat().st_mtime_ns:
        raise SystemExit("reply.json 在导出复核包后有修改，重新运行 batch.py review。")
    items = read(meta_path)["items"]
    patches: dict[tuple[str, str], dict] = {
        (platform, path.name.split(".")[1]): {}
        for platform in platforms for path in work_dir(platform).glob("review.part*.meta.json")
    }
    for rid, value in read(patch_path).items():
        if rid not in items:
            raise SystemExit(f"review-patch.json 包含未知编号 {rid}。")
        targets = items[rid]["targets"]
        values = value if isinstance(value, dict) else {"*": value}
        unknown = values.keys() - targets.keys() - {"*"}
        if unknown:
            raise SystemExit(f"review-patch.json 的 {rid} 包含不属于该组的 key：{'、'.join(sorted(unknown))}")
        for key, (platform, part, platform_rid) in targets.items():
            new = values.get(key, values.get("*"))
            if new is not None:
                patches[platform, part].setdefault(platform_rid, {})[key.removeprefix(f"{platform}:")] = new
    for (platform, part), patch in patches.items():
        write(work_dir(platform) / f"review-patch.{part}.json", patch)
    for platform in platforms:
        quiet(f"应用 {platform} 复核补丁", import_from_ai.apply_review, platform)


def build(platform: str) -> None:
    merge_parts.main(platform)
    normalize.main(platform, False)
    import_from_ai.main(platform, None, None)
    diff_report.main(platform, "translated.json", True)
    diff_report.main(platform, "translated.json")
    build_strings.main(platform, "translated.json")


def finish(preview: bool) -> None:
    state = read(STATE)
    if state["batched"]:
        apply_patch(state["batched"])
    for platform in state["platforms"]:
        if platform in state["uploaded"]:
            continue
        quiet(f"合并打包 {platform}", build, platform)
        work = work_dir(platform)
        manifest, translated = read(work / "update.json"), read(work / "translated.json")
        hits = [k for k in manifest["added"] + manifest["changed"] if normalize.normalize(translated[k]["final"])[1]]
        if hits:
            print(f"{platform}：本轮译文命中规范化规则 {'、'.join(hits)}")
        result = quiet(f"{'预览' if preview else '上传'} {platform}", upload.main, platform, preview)
        if preview:
            print(f"{platform}：网站识别修改 {result['change']}，新增 {result['add']}，"
                  f"删除 {result['remove']}，恢复 {result['restore']}")
            continue
        state["uploaded"][platform] = result
        write(STATE, state)
        print(f"{platform}：{result['before']['filename']} → {result['after']['filename']}，"
              f"本轮有效词条 {result['round']}，线上一致 {result['same']}，导入残留 {len(result['residual'])}")
        for label, name in (("未生效", "differ"), ("本轮以外变化", "others")):
            if result[name]:
                print(f"  {label} {len(result[name])}：{'、'.join(result[name])}")
    if not preview:
        print(f"版本、SHA-256 与残留清单 → {STATE.relative_to(ROOT)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare", help="下载英文并导出合批初译包")
    prepare_parser.add_argument("platforms", nargs="*", choices=PLATFORMS, default=PLATFORMS)
    review_parser = commands.add_parser("review", help="校验初译并导出合批复核包")
    review_parser.add_argument("--full", action="store_true", help="固定换词沿用旧译的条目也全部进入复核")
    finish_parser = commands.add_parser("finish", help="应用复核补丁、合并打包并上传核验")
    finish_parser.add_argument("--preview", action="store_true", help="只到网站导入预览为止，不提交")
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(list(args.platforms))
    elif args.command == "review":
        review(args.full)
    else:
        finish(args.preview)

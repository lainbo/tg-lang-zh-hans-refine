#!/usr/bin/env python3
"""归档当前成果，安装已下载的官方源，只导出需要审校的增量，并精简更早的归档。"""
from __future__ import annotations
import argparse
from datetime import datetime
import filecmp
import hashlib
import json
from pathlib import Path
import shutil
from zoneinfo import ZoneInfo

from _common import PLATFORMS, parse_resource, platform_dirs, resource_suffix
from export_for_ai import main as export
from import_from_ai import validate
from merge import main as merge
from parse_strings import main as parse


# 可由本归档或前一份归档的 merged.json、translated.json 重新得到的 work 文件
DERIVED_FILES = ("report.html", "update-report.html", "translated.reused.json", "translation-memory.json")


def slim_archive(archive: Path, parsed: Path) -> int:
    """删除旧归档中可重建的文件、改写前的 .bak 以及与当前参考数据相同的副本，返回删除的文件数。"""
    files = {archive / "parsed" / "en.json", *(archive / "work").glob("*.bak")}
    files.update(archive / "work" / name for name in DERIVED_FILES)
    files.update(path for path in (archive / "dist").rglob("*") if path.is_file())
    files.update(
        path for path in (archive / "parsed").glob("*.json")
        if (parsed / path.name).exists() and filecmp.cmp(path, parsed / path.name, shallow=False)
    )
    files = {path for path in files if path.exists()}
    for path in files:
        path.unlink()
    return len(files)


def main(platform: str, en_path: Path, chunk: int | None = None) -> None:
    if chunk is not None and chunk <= 0:
        raise SystemExit("--chunk 必须为正整数")
    dirs = platform_dirs(platform)
    work = dirs["work"]
    old = json.loads((work / "merged.json").read_text(encoding="utf-8"))
    translated = json.loads((work / "translated.json").read_text(encoding="utf-8"))
    problems = validate(old, translated)
    if problems:
        raise SystemExit(f"当前译文有 {len(problems)} 个问题，请先修复再开始新一轮。")
    en_path = en_path.resolve()
    content = en_path.read_bytes()
    text = content.decode("utf-8-sig")
    incoming = parse_resource(text, platform)
    if not incoming:
        raise SystemExit(f"下载文件为空或无法解析为 {resource_suffix(platform)}。")
    if len(incoming.keys() & old.keys()) < len(old) / 2:
        raise SystemExit("新旧英文 key 重合不足一半，请检查下载的平台。")

    stamp = datetime.now(ZoneInfo("Asia/Taipei")).strftime("%Y%m%d-%H%M%S-%f")
    archive = work / "history" / stamp
    archive.mkdir(parents=True)
    for name in ("raw", "parsed", "dist"):
        shutil.copytree(dirs[name], archive / name)
    (archive / "work").mkdir()
    for path in list(work.iterdir()):
        if path.is_file() and path.name != ".gitkeep":
            shutil.move(str(path), archive / "work" / path.name)

    (dirs["raw"] / ("en" + resource_suffix(platform))).write_text(text, encoding="utf-8")
    parse(platform)
    merge(platform)
    baseline = json.loads((work / "merged.json").read_text(encoding="utf-8"))
    added = sorted(baseline.keys() - old.keys())
    removed = sorted(old.keys() - baseline.keys())
    changed = sorted(k for k in baseline.keys() & old.keys() if baseline[k]["en"] != old[k]["en"])
    review_keys = set(added + changed)
    review = {k: dict(baseline[k]) for k in sorted(review_keys)}
    for key in changed:
        review[key]["previous_en"] = old[key]["en"]
    reused = {k: translated[k] for k in sorted(baseline.keys() - review_keys)}
    memory = {k: {"en": old[k]["en"], "final": translated[k]["final"]} for k in sorted(old)}
    manifest = {
        "platform": platform,
        "created_at": datetime.now(ZoneInfo("Asia/Taipei")).isoformat(timespec="seconds"),
        "archive": str(archive.relative_to(work)),
        "sources": {"en": {"filename": en_path.name, "sha256": hashlib.sha256(content).hexdigest()}},
        "previous_total": len(old), "total": len(baseline),
        "added": added, "changed": changed, "removed": removed, "reused_count": len(reused),
    }
    for name, data in (("update.json", manifest), ("translated.reused.json", reused),
                       ("translation-memory.json", memory)):
        (work / name).write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    export(platform, chunk, review)
    slimmed = sum(slim_archive(path, dirs["parsed"]) for path in archive.parent.iterdir() if path != archive)
    print(f"新增 {len(added)}，原文变化 {len(changed)}，移除 {len(removed)}，复用 {len(reused)}。")
    print(f"上一轮完整备份 → {archive}")
    print(f"精简更早的归档：删除 {slimmed} 个冗余文件")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=PLATFORMS)
    parser.add_argument("--en", type=Path, required=True)
    parser.add_argument("--chunk", type=int, default=None, help="可选：覆盖默认分层切片上限（默认 fast=350, deep=120）")
    args = parser.parse_args()
    main(args.platform, args.en, args.chunk)

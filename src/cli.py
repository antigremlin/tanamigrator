#!/usr/bin/env python3
"""Command-line interface for Tana Migrator."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Iterable, List, Tuple

from src.core.converter import TanaToObsidian
from src.core.models import ConversionSettings, SupertagConfig, create_default_supertag_config
from src.core.scanner import TanaExportScanner


def _split_csv(value: str | None) -> List[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _index_supertags(infos) -> Tuple[dict, dict]:
    by_id = {info.id: info for info in infos}
    by_name = {}
    for info in infos:
        key = info.name.lower()
        by_name.setdefault(key, []).append(info)
    return by_id, by_name


def _resolve_supertag_tokens(tokens: Iterable[str], infos) -> List[str]:
    by_id, by_name = _index_supertags(infos)
    resolved_ids = []
    for raw in tokens:
        token = raw.strip()
        if token.startswith("#"):
            token = token[1:]
        if token in by_id:
            resolved_ids.append(token)
            continue
        key = token.lower()
        if key in by_name:
            matches = by_name[key]
            if len(matches) > 1:
                ids = ", ".join(info.id for info in matches)
                raise ValueError(f"Supertag name '{raw}' is ambiguous; matches IDs: {ids}")
            resolved_ids.append(matches[0].id)
            continue
        raise ValueError(f"Unknown supertag: {raw}")
    return resolved_ids


def _parse_folder_mappings(values: Iterable[str]) -> List[Tuple[str, str]]:
    mappings = []
    for raw in values:
        if "=" not in raw:
            raise ValueError(f"Invalid folder mapping '{raw}'. Use 'tag=Folder'.")
        tag, folder = raw.split("=", 1)
        tag = tag.strip()
        folder = folder.strip()
        if not tag:
            raise ValueError(f"Invalid folder mapping '{raw}'. Missing tag name or ID.")
        if not folder:
            raise ValueError(f"Invalid folder mapping '{raw}'. Missing folder name.")
        if Path(folder).is_absolute():
            raise ValueError(f"Folder mapping '{raw}' must be a relative subfolder.")
        mappings.append((tag, folder))
    return mappings


def _print_supertags(infos):
    print("Discovered supertags:")
    for info in infos:
        special = f" ({info.special_type})" if info.special_type else ""
        print(f"- {info.name}{special}: id={info.id} count={info.instance_count}")


def _build_supertag_configs(
    infos,
    include_ids: Iterable[str],
    include_all: bool,
) -> List[SupertagConfig]:
    configs = []
    include_set = set(include_ids)
    for info in infos:
        config = create_default_supertag_config(info)
        if include_all:
            config.include = True
        if include_set:
            if info.id in include_set:
                config.include = True
                configs.append(config)
            continue
        if config.include:
            configs.append(config)
    return configs


def _make_progress_printer(quiet: bool):
    if quiet:
        return None

    def _printer(progress):
        if progress.message:
            print(f"[{progress.phase}] {progress.message}")
        else:
            print(f"[{progress.phase}]")

    return _printer


def _parse_args(argv: List[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert a Tana JSON export to Obsidian-compatible markdown."
    )
    parser.add_argument("--json", "-j", required=True, type=Path, help="Path to Tana JSON export")
    parser.add_argument("--out", "-o", type=Path, help="Output directory for markdown files")
    parser.add_argument(
        "--list-supertags",
        action="store_true",
        help="List discovered supertags and exit",
    )
    parser.add_argument(
        "--supertags",
        help="Comma-separated list of supertag names or IDs to include",
    )
    parser.add_argument(
        "--exclude-supertags",
        help="Comma-separated list of supertag names or IDs to exclude",
    )
    parser.add_argument(
        "--include-all",
        action="store_true",
        help="Include all discovered supertags (including week/year/field-definition)",
    )
    parser.add_argument(
        "--folder",
        action="append",
        default=[],
        help="Supertag folder mapping in the form tag=Subfolder (repeatable)",
    )
    parser.add_argument(
        "--download-images",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Download images and PDFs referenced in the export",
    )
    parser.add_argument(
        "--include-library-nodes",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include referenced nodes without supertags",
    )
    parser.add_argument(
        "--ignore-trash",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Ignore items located in Tana trash",
    )
    parser.add_argument(
        "--attachments-folder",
        default="Attachments",
        help="Subfolder for downloaded images and PDFs",
    )
    parser.add_argument(
        "--untagged-library-folder",
        default="",
        help="Subfolder for untagged library nodes (empty = root)",
    )
    parser.add_argument("--quiet", action="store_true", help="Reduce console output")

    args = parser.parse_args(argv)

    if not args.list_supertags and not args.out:
        parser.error("--out is required unless --list-supertags is set.")

    return args


def main(argv: List[str] | None = None) -> int:
    args = _parse_args(argv)

    json_path = args.json.expanduser().resolve()
    if not json_path.exists():
        print(f"JSON file not found: {json_path}", file=sys.stderr)
        return 2

    progress_cb = _make_progress_printer(args.quiet)
    scanner = TanaExportScanner(
        json_path=json_path,
        progress_callback=progress_cb,
        ignore_trash=args.ignore_trash,
    )
    supertag_infos = scanner.scan()

    if args.list_supertags:
        _print_supertags(supertag_infos)
        return 0

    include_tokens = _split_csv(args.supertags)
    exclude_tokens = _split_csv(args.exclude_supertags)

    try:
        include_ids = _resolve_supertag_tokens(include_tokens, supertag_infos)
        exclude_ids = set(_resolve_supertag_tokens(exclude_tokens, supertag_infos))
        folder_mappings = _parse_folder_mappings(args.folder)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if args.include_all:
        include_ids = []

    configs = _build_supertag_configs(
        infos=supertag_infos,
        include_ids=include_ids,
        include_all=args.include_all,
    )

    config_by_id = {config.supertag_id: config for config in configs}

    if exclude_ids:
        for tag_id in exclude_ids:
            if tag_id in config_by_id:
                config_by_id[tag_id].include = False

    if folder_mappings:
        for token, folder in folder_mappings:
            resolved_id = _resolve_supertag_tokens([token], supertag_infos)[0]
            if resolved_id not in config_by_id:
                info = next(info for info in supertag_infos if info.id == resolved_id)
                config = create_default_supertag_config(info)
                config.include = True
                config_by_id[resolved_id] = config
            config_by_id[resolved_id].output_folder = folder

    final_configs = [config for config in config_by_id.values() if config.include]

    settings = ConversionSettings(
        json_path=json_path,
        output_dir=args.out.expanduser().resolve(),
        supertag_configs=final_configs,
        download_images=args.download_images,
        include_library_nodes=args.include_library_nodes,
        attachments_folder=args.attachments_folder,
        untagged_library_folder=args.untagged_library_folder,
    )

    converter = TanaToObsidian(
        settings=settings,
        progress_callback=progress_cb,
    )
    result = converter.run()

    if not result.success:
        print(f"Conversion failed: {result.error_message}", file=sys.stderr)
        return 1

    if not args.quiet:
        print("")
        print("Conversion complete.")
        print(f"Daily notes exported: {result.daily_notes_count}")
        print(f"Blank daily notes skipped: {result.blank_daily_notes_skipped}")
        print(f"Tagged nodes: {result.tagged_nodes_count}")
        print(f"Orphan nodes: {result.orphan_nodes_count}")
        print(f"Referenced nodes: {result.referenced_nodes_count}")
        print(f"Images downloaded: {result.images_downloaded}")
        print(f"Files written: {result.files_written}")
        if result.image_errors:
            print(f"Image download errors: {len(result.image_errors)}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

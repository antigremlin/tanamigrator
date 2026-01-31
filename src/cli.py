#!/usr/bin/env python3
"""Command-line interface for Tana Migrator."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Iterable, List, Tuple

from src.core.converter import TanaToObsidian
from src.core.models import (
    ConversionSettings,
    FieldMapping,
    SupertagConfig,
    create_default_supertag_config,
)
from src.core.scanner import TanaExportScanner


def _split_csv(value: object) -> List[str]:
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [item.strip() for item in str(value).split(",") if item.strip()]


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


def _load_config(path: Path) -> dict:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        raise ValueError(f"Config file not found: {path}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"Config file is not valid JSON: {exc}")

    if not isinstance(data, dict):
        raise ValueError("Config file root must be a JSON object.")

    return data


def _normalize_field_mappings(raw: object) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("Config field_mappings must be an object.")

    normalized = {}
    for tag_key, spec in raw.items():
        if isinstance(spec, list):
            entries = spec
        elif isinstance(spec, dict):
            if "field" in spec or "id" in spec:
                entries = [spec]
            else:
                entries = []
                for field_key, settings in spec.items():
                    if settings is None:
                        settings = {}
                    if not isinstance(settings, dict):
                        raise ValueError(
                            f"Field mapping for '{tag_key}.{field_key}' must be an object."
                        )
                    entry = {"field": field_key}
                    entry.update(settings)
                    entries.append(entry)
        else:
            raise ValueError(
                f"Field mappings for '{tag_key}' must be a list or object."
            )

        normalized[tag_key] = entries

    return normalized


def _default_mapping_for_field(field_info) -> FieldMapping:
    frontmatter = field_info.name.lower().replace(" ", "_")
    if field_info.field_type == "options_from_supertag":
        return FieldMapping(
            field_id=field_info.id,
            field_name=field_info.name,
            frontmatter_name=frontmatter,
            include=True,
            transform="wikilink",
        )
    if field_info.field_type == "system_done":
        return FieldMapping(
            field_id=field_info.id,
            field_name=field_info.name,
            frontmatter_name="status",
            include=True,
            transform="status",
        )
    return FieldMapping(
        field_id=field_info.id,
        field_name=field_info.name,
        frontmatter_name=frontmatter,
        include=True,
        transform="none",
    )


def _apply_field_mappings(
    field_mapping_spec: dict,
    supertag_infos,
    config_by_id: dict,
):
    for tag_token, entries in field_mapping_spec.items():
        tag_id = _resolve_supertag_tokens([tag_token], supertag_infos)[0]
        if tag_id not in config_by_id:
            info = next(info for info in supertag_infos if info.id == tag_id)
            config = create_default_supertag_config(info)
            config.include = True
            config_by_id[tag_id] = config

        config = config_by_id[tag_id]
        info = next(info for info in supertag_infos if info.id == tag_id)

        fields_by_id = {field.id: field for field in info.fields}
        fields_by_name = {field.name.lower(): field for field in info.fields}
        mappings_by_id = {mapping.field_id: mapping for mapping in config.field_mappings}

        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError(
                    f"Field mapping entries for '{tag_token}' must be objects."
                )
            field_token = entry.get("field") or entry.get("id")
            if not field_token:
                raise ValueError(
                    f"Field mapping for '{tag_token}' must include 'field' or 'id'."
                )

            if field_token in fields_by_id:
                field_info = fields_by_id[field_token]
            else:
                field_info = fields_by_name.get(str(field_token).lower())

            if not field_info:
                raise ValueError(
                    f"Unknown field '{field_token}' for supertag '{tag_token}'."
                )

            mapping = mappings_by_id.get(field_info.id)
            if not mapping:
                mapping = _default_mapping_for_field(field_info)
                config.field_mappings.append(mapping)
                mappings_by_id[field_info.id] = mapping

            if "frontmatter" in entry:
                mapping.frontmatter_name = entry["frontmatter"]
            if "include" in entry:
                mapping.include = bool(entry["include"])
            if "transform" in entry:
                mapping.transform = entry["transform"]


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


def _summarize_folder_counts(converter, result) -> dict:
    output_dir = converter.output_dir
    folder_counts = {}

    daily_notes_dir = output_dir
    if converter.day_tag_id and converter.day_tag_id in converter.supertag_folders:
        folder_name = converter.supertag_folders[converter.day_tag_id]
        if folder_name:
            daily_notes_dir = output_dir / folder_name

    if result.daily_notes_count:
        folder_counts[daily_notes_dir] = folder_counts.get(daily_notes_dir, 0) + result.daily_notes_count

    for _, entries in converter.pending_merges.items():
        folder = entries[0][2] if entries else output_dir
        folder_counts[folder] = folder_counts.get(folder, 0) + 1

    if result.referenced_nodes_count:
        if converter.settings.untagged_library_folder:
            ref_folder = output_dir / converter.settings.untagged_library_folder
        else:
            ref_folder = output_dir
        folder_counts[ref_folder] = folder_counts.get(ref_folder, 0) + result.referenced_nodes_count

    return folder_counts


def _parse_args(argv: List[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert a Tana JSON export to Obsidian-compatible markdown."
    )
    parser.add_argument("--json", "-j", required=True, type=Path, help="Path to Tana JSON export")
    parser.add_argument("--out", "-o", type=Path, help="Output directory for markdown files")
    parser.add_argument("--config", type=Path, help="Path to JSON config file")
    parser.add_argument(
        "--list-supertags",
        action="store_true",
        help="List discovered supertags and exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print resolved settings without writing files",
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

    if not args.list_supertags and not args.dry_run and not args.out:
        parser.error("--out is required unless --list-supertags is set.")

    return args


def main(argv: List[str] | None = None) -> int:
    args = _parse_args(argv)

    json_path = args.json.expanduser().resolve()
    if not json_path.exists():
        print(f"JSON file not found: {json_path}", file=sys.stderr)
        return 2

    config = {}
    if args.config:
        try:
            config = _load_config(args.config.expanduser().resolve())
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    progress_cb = _make_progress_printer(args.quiet)
    scanner = TanaExportScanner(
        json_path=json_path,
        progress_callback=progress_cb,
        ignore_trash=bool(config.get("ignore_trash", args.ignore_trash)),
    )
    supertag_infos = scanner.scan()

    if args.list_supertags:
        _print_supertags(supertag_infos)
        return 0

    include_tokens = _split_csv(args.supertags or config.get("supertags"))
    exclude_tokens = _split_csv(args.exclude_supertags or config.get("exclude_supertags"))
    include_all = bool(config.get("include_all", False) or args.include_all)
    config_folders = config.get("folders") or {}
    config_field_mappings = _normalize_field_mappings(config.get("field_mappings"))

    folder_values = list(args.folder)
    if config_folders:
        if not isinstance(config_folders, dict):
            print("Config folders must be an object mapping tag to folder.", file=sys.stderr)
            return 2
        for tag, folder in config_folders.items():
            folder_values.append(f"{tag}={folder}")

    try:
        include_ids = _resolve_supertag_tokens(include_tokens, supertag_infos)
        exclude_ids = set(_resolve_supertag_tokens(exclude_tokens, supertag_infos))
        folder_mappings = _parse_folder_mappings(folder_values)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if include_all:
        include_ids = []

    configs = _build_supertag_configs(
        infos=supertag_infos,
        include_ids=include_ids,
        include_all=include_all,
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

    if config_field_mappings:
        try:
            _apply_field_mappings(config_field_mappings, supertag_infos, config_by_id)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    final_configs = [config for config in config_by_id.values() if config.include]

    settings = ConversionSettings(
        json_path=json_path,
        output_dir=(args.out.expanduser().resolve() if args.out else Path.cwd().resolve()),
        supertag_configs=final_configs,
        download_images=bool(config.get("download_images", args.download_images)),
        dry_run=args.dry_run,
        include_library_nodes=bool(
            config.get("include_library_nodes", args.include_library_nodes)
        ),
        attachments_folder=config.get("attachments_folder", args.attachments_folder),
        untagged_library_folder=config.get(
            "untagged_library_folder", args.untagged_library_folder
        ),
    )

    converter = TanaToObsidian(
        settings=settings,
        progress_callback=progress_cb,
    )
    result = converter.run()

    if not result.success:
        print(f"Conversion failed: {result.error_message}", file=sys.stderr)
        return 1

    if args.dry_run:
        folder_counts = _summarize_folder_counts(converter, result)
        total_files = sum(folder_counts.values())

        print("Dry run: no files will be written.")
        print(f"Input JSON: {json_path}")
        print(f"Output dir: {settings.output_dir}")
        print(f"Total files: {total_files}")
        print("Files by folder:")

        def _relative_label(path: Path) -> str:
            if path == settings.output_dir:
                return "(root)"
            try:
                return f"{path.relative_to(settings.output_dir)}/"
            except ValueError:
                return f"{path}/"

        for folder, count in sorted(folder_counts.items(), key=lambda item: str(_relative_label(item[0]))):
            print(f"- {_relative_label(folder)} {count}")

        return 0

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

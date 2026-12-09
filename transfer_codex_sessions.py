#!/usr/bin/env python3
"""Transfer ChatGPT/Codex desktop threads from one CODEX_HOME to another.

Every thread (completed, failed, interrupted, archived) is copied from the source
home into the target home. Login files (auth.json, installation_id) and
account-bound settings are never touched, so each home keeps its own login.

Pass --pinned-only to copy just the pinned threads and the subagent threads they spawned.

A pinned thread that ends up pinned in the target is unpinned in the source, so it is
pinned in one home only. Pass --keep-source-pins to leave the source's pins alone.

Defaults to a dry run. Pass --apply to write. Quit every ChatGPT app instance first.

    python3 transfer_codex_sessions.py --source ~/.chatgpt-2 --target ~/.chatgpt-3
    python3 transfer_codex_sessions.py --source ~/.chatgpt-2 --target ~/.chatgpt-3 --apply
    python3 transfer_codex_sessions.py --source ~/.chatgpt-2 --target ~/.chatgpt-3 --pinned-only --apply
    python3 transfer_codex_sessions.py --target ~/.chatgpt-3 --restore ~/.chatgpt-3.transfer-backup-<timestamp>
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import filecmp
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

STATE_DATABASE = "state_5.sqlite"
HISTORY_DATABASE = "thread_history_1.sqlite"
AUXILIARY_THREAD_DATABASES = ("goals_1.sqlite", "queue_1.sqlite", "memories_1.sqlite")
CATALOG_DATABASE = "sqlite/codex.db"
SETTINGS_DATABASE = ".codex-global-state.sqlite"
BACKED_UP_DATABASES = (
    STATE_DATABASE,
    HISTORY_DATABASE,
    *AUXILIARY_THREAD_DATABASES,
    CATALOG_DATABASE,
    SETTINGS_DATABASE,
)
DUPLICATES_FILE = "transfer_duplicates.json"
BACKED_UP_FILES = ("config.toml", "session_index.jsonl", DUPLICATES_FILE)
ROLLOUT_DIRECTORIES = ("sessions", "archived_sessions")
THREAD_ASSET_DIRECTORIES = ("visualizations", "ambient-suggestions", "attachments", "generated_images")
TRIGGER_MAINTAINED_TABLES = frozenset({"queued_thread_revisions"})
STATE_THREAD_TABLES = (
    ("thread_read_receipts", "thread_id"),
    ("thread_attachments", "thread_id"),
    ("thread_dynamic_tools", "thread_id"),
    ("guardian_review_feedback", "thread_id"),
    ("thread_spawn_edges", "child_thread_id"),
    ("session_model_ids", "session_id"),
)
LOCAL_CATALOG_HOST = "local"
SIGNED_OUT_OWNER = "signed-out"
OWNER_SCOPE_PREFIX = "electron-owner-atoms:"
OWNER_VALUE_PREFIX = "electron-owner-value:"
TRANSFERRED_SCOPES = frozenset({"global", "atom"})

DICTIONARY_SETTINGS = frozenset(
    {
        "thread-descriptions-v1",
        "thread-project-membership-host-ids",
        "client-thread-bindings-v1",
        "heartbeat-thread-permissions-by-id",
        "thread-user-activity-times-v1",
        "recent-workspace-files-v3",
        "composer-prompt-drafts-v2",
        "queued-follow-ups",
    }
)
OWNER_VALUE_DICTIONARY_SETTINGS = frozenset({"thread-projectless-output-directories", "thread-workspace-root-hints"})
LIST_SETTINGS = frozenset({"projectless-thread-ids"})
CLIENT_THREAD_ID_SETTING_PREFIX = "thread-client-id-v1:"
COPIED_IF_MISSING_SETTING_PREFIXES = (CLIENT_THREAD_ID_SETTING_PREFIX, "thread-reference-capability:")
PROJECT_EXPANDED_SETTING_PREFIX = "sidebar-project-expanded-v1-codex:"
UNIFIED_PROJECT_ORDER_PREFIX = "codex:project:"
APP_SERVER_PROJECT_SETTING = "app-server-project-id-by-legacy-project-id-by-host"
COMPRESSED_ROLLOUT_SUFFIX = ".zst"
ROLLOUT_IDENTIFIER = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
ROLLOUT_FILE_NAME = re.compile(
    rf"rollout-\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}-\d{{2}}-\d{{2}}-"
    rf"(?P<thread_id>{ROLLOUT_IDENTIFIER})(?:_(?P<rollout_id>{ROLLOUT_IDENTIFIER}))?\.jsonl(?:\.zst)?"
)
REPLACED_BACKUP_DIRECTORY = "replaced"
# On an update the target keeps its own placement of the thread; everything else comes from the source.
TARGET_OWNED_THREAD_COLUMNS = (
    "is_pinned",
    "thread_section_id",
    "section_position",
    "section_entered_at_ms",
    "project_id",
)
# Per-thread settings where the source's entry replaces the target's for an updated thread.
SOURCE_WINS_FOR_UPDATED_SETTINGS = frozenset({"thread-descriptions-v1", "thread-user-activity-times-v1"})
ORDINAL_FIELD = re.compile(rb'"ordinal":\s*(\d+)')
THREAD_ID_MAP_TABLE = "thread_id_map"
PINNED_SECTION_NAME = "Pinned"
# Settings (in any scope) listing pinned threads, by thread ID or by an item that contains it.
PINNED_THREAD_LIST_SETTINGS = frozenset(
    {"pinned-thread-ids", "app-server-pinned-thread-order-v1", "unified-sidebar-pinned-order-v1"}
)
# Source databases changed by unpinning, backed up under SOURCE_BACKUP_DIRECTORY.
SOURCE_BACKUP_DIRECTORY = "source"
SOURCE_BACKED_UP_DATABASES = (STATE_DATABASE, SETTINGS_DATABASE)
ATTACHMENT_REFERENCE = re.compile(rb"attachments/([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})")
BARE_TOML_KEY = re.compile(r"[A-Za-z0-9_-]+")


class TransferError(Exception):
    pass


@dataclass
class Selection:
    """What a partial transfer is limited to."""

    thread_ids: set[str]
    legacy_project_ids: set[str] = field(default_factory=set)
    app_server_project_ids: set[str] = field(default_factory=set)

    def mentions_thread(self, text: object) -> bool:
        return isinstance(text, str) and any(thread_id in text for thread_id in self.thread_ids)


@dataclass
class Duplicate:
    """A source thread copied under a new thread ID because the target has a different history for it."""

    new_id: str
    head_path: Path
    # Source rollout file -> target file, for the rollouts that belong to the thread itself.
    files: dict[Path, Path]
    # Old -> new identifiers to rewrite inside those rollouts: the thread ID and its rollout IDs.
    id_replacements: dict[str, str]
    title_suffix: str


@dataclass
class TransferContext:
    source_home: Path
    target_home: Path
    apply: bool
    pinned_only: bool = False
    keep_source_pins: bool = False
    selection: Selection | None = None
    backup_directory: Path | None = None
    created_files: list[str] = field(default_factory=list)
    created_directories: list[str] = field(default_factory=list)
    backed_up_files: list[str] = field(default_factory=list)
    absent_files: list[str] = field(default_factory=list)
    # Threads already in the target whose source history extends the target's: their rollouts get replaced.
    updated_thread_ids: set[str] = field(default_factory=set)
    # Target rollout files overwritten or removed by an update, saved under REPLACED_BACKUP_DIRECTORY.
    replaced_files: list[str] = field(default_factory=list)
    # Rollout paths (relative to either home) that are written by an update or a duplication, not by the plain copy.
    handled_paths: set[Path] = field(default_factory=set)
    # Threads whose history diverged between the homes: source thread ID -> its copy under a new ID.
    duplicates: dict[str, Duplicate] = field(default_factory=dict)
    # Source databases backed up before unpinning, relative to the source home.
    source_backed_up_files: list[str] = field(default_factory=list)

    def log(self, message: str) -> None:
        prefix = "" if self.apply else "[dry-run] "
        print(f"{prefix}{message}")

    def relative_to_target(self, path: Path) -> str:
        return str(path.relative_to(self.target_home))


@dataclass
class ProjectMapping:
    app_server: dict[str, str] = field(default_factory=dict)
    legacy: dict[str, str] = field(default_factory=dict)
    root_paths: set[str] = field(default_factory=set)


def quote_identifier(identifier: str) -> str:
    escaped = identifier.replace('"', '""')
    return f'"{escaped}"'


def read_only_uri(path: Path) -> str:
    return f"{path.as_uri()}?mode=ro"


def table_columns(connection: sqlite3.Connection, schema: str, table: str) -> list[str]:
    return [row[1] for row in connection.execute(f"PRAGMA {schema}.table_info({quote_identifier(table)})")]


def table_names(connection: sqlite3.Connection, schema: str) -> list[str]:
    rows = connection.execute(
        f"SELECT name FROM {schema}.sqlite_master "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' AND name <> '_sqlx_migrations' ORDER BY name"
    )
    return [row[0] for row in rows]


def migration_versions(connection: sqlite3.Connection, schema: str) -> set[int]:
    if not table_columns(connection, schema, "_sqlx_migrations"):
        return set()
    return {row[0] for row in connection.execute(f"SELECT version FROM {schema}._sqlx_migrations")}


def find_running_app_processes() -> list[str]:
    output = subprocess.run(["ps", "-Ax", "-o", "pid=,comm="], capture_output=True, text=True, check=True).stdout
    return [line.strip() for line in output.splitlines() if "/ChatGPT.app/Contents/" in line]


def ensure_app_closed(strict: bool) -> None:
    running_processes = find_running_app_processes()
    if not running_processes:
        return
    message = f"ChatGPT app is running ({len(running_processes)} processes). Quit every instance first."
    if strict:
        raise TransferError(message)
    print(f"WARNING: {message}")


def open_merge_connection(target_path: Path, source_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(target_path.as_uri(), uri=True, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 5000")
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("ATTACH DATABASE ? AS source", (read_only_uri(source_path),))
    return connection


def load_transfer_thread_ids(
    connection: sqlite3.Connection, thread_ids: Iterable[str], table: str = "transfer_thread_ids"
) -> None:
    connection.execute(f"CREATE TEMP TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY)")
    connection.execute(f"DELETE FROM temp.{table}")
    connection.executemany(f"INSERT INTO temp.{table} (id) VALUES (?)", [(thread_id,) for thread_id in thread_ids])


def load_thread_id_map(connection: sqlite3.Connection, context: TransferContext) -> None:
    """Make the new IDs of duplicated threads available to SQL as temp.thread_id_map."""
    connection.execute(f"CREATE TEMP TABLE IF NOT EXISTS {THREAD_ID_MAP_TABLE} (source_id TEXT PRIMARY KEY, target_id TEXT)")
    connection.execute(f"DELETE FROM temp.{THREAD_ID_MAP_TABLE}")
    connection.executemany(
        f"INSERT INTO temp.{THREAD_ID_MAP_TABLE} (source_id, target_id) VALUES (?, ?)",
        [(source_id, duplicate.new_id) for source_id, duplicate in context.duplicates.items()],
    )


def count_foreign_key_violations(connection: sqlite3.Connection) -> int:
    return len(connection.execute("PRAGMA main.foreign_key_check").fetchall())


@contextlib.contextmanager
def merge_transaction(connection: sqlite3.Connection, context: TransferContext) -> Iterator[None]:
    violations_before = count_foreign_key_violations(connection)
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("PRAGMA defer_foreign_keys = ON")
    try:
        yield
        violations_after = count_foreign_key_violations(connection)
        if violations_after > violations_before:
            raise TransferError(f"merge would add {violations_after - violations_before} foreign key violations")
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    connection.execute("COMMIT" if context.apply else "ROLLBACK")


def ensure_columns_compatible(connection: sqlite3.Connection, table: str, source_columns: list[str]) -> None:
    target_columns = table_columns(connection, "main", table)
    if not target_columns:
        raise TransferError(f"target is missing table {table}; open the target home once with the same app version")
    missing_columns = [column for column in source_columns if column not in target_columns]
    if missing_columns:
        raise TransferError(f"target table {table} lacks columns {missing_columns}; update the app and open the target once")


def copy_thread_rows(connection: sqlite3.Connection, table: str, thread_column: str) -> int:
    """Copy a table's rows for the transferred threads; a duplicated thread's rows get its new ID."""
    source_columns = table_columns(connection, "source", table)
    if not source_columns:
        return 0
    ensure_columns_compatible(connection, table, source_columns)
    column_list = ", ".join(quote_identifier(column) for column in source_columns)
    id_columns = {thread_column, "parent_thread_id"}
    select_list = ", ".join(
        f"COALESCE((SELECT target_id FROM temp.{THREAD_ID_MAP_TABLE} WHERE source_id = {quote_identifier(column)}), "
        f"{quote_identifier(column)})"
        if column in id_columns
        else quote_identifier(column)
        for column in source_columns
    )
    cursor = connection.execute(
        f"INSERT OR IGNORE INTO main.{quote_identifier(table)} ({column_list}) "
        f"SELECT {select_list} FROM source.{quote_identifier(table)} "
        f"WHERE {quote_identifier(thread_column)} IN (SELECT id FROM temp.transfer_thread_ids)"
    )
    return cursor.rowcount


def insert_row(connection: sqlite3.Connection, table: str, row: dict[str, object], replace: bool = False) -> int:
    columns = list(row)
    column_list = ", ".join(quote_identifier(column) for column in columns)
    placeholders = ", ".join("?" for _ in columns)
    conflict_action = "REPLACE" if replace else "IGNORE"
    cursor = connection.execute(
        f"INSERT OR {conflict_action} INTO main.{quote_identifier(table)} ({column_list}) VALUES ({placeholders})",
        [row[column] for column in columns],
    )
    return cursor.rowcount


def rebase_into_target(context: TransferContext, path_text: str) -> Path:
    path = Path(path_text)
    for source_root in (context.source_home, context.source_home.resolve()):
        if path.is_relative_to(source_root):
            return context.target_home / path.relative_to(source_root)
    raise TransferError(f"path {path_text} is outside the source home {context.source_home}")


def validate_homes(context: TransferContext) -> None:
    for home in (context.source_home, context.target_home):
        if not (home / STATE_DATABASE).is_file():
            raise TransferError(f"{home} is not an initialised Codex home (missing {STATE_DATABASE})")
    if context.source_home.resolve() == context.target_home.resolve():
        raise TransferError("source and target are the same directory")
    for file_name in (STATE_DATABASE, HISTORY_DATABASE):
        source_path = context.source_home / file_name
        target_path = context.target_home / file_name
        if not (source_path.exists() and target_path.exists()):
            continue
        with contextlib.closing(sqlite3.connect(read_only_uri(target_path), uri=True)) as connection:
            connection.execute("ATTACH DATABASE ? AS source", (read_only_uri(source_path),))
            missing_versions = migration_versions(connection, "source") - migration_versions(connection, "main")
        if missing_versions:
            raise TransferError(
                f"target {file_name} lacks migrations {sorted(missing_versions)}; open the target home once with the newer app"
            )


def read_source_threads(context: TransferContext) -> list[dict[str, object]]:
    with contextlib.closing(sqlite3.connect(read_only_uri(context.source_home / STATE_DATABASE), uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute("SELECT * FROM threads ORDER BY created_at_ms, id").fetchall()
    return [dict(row) for row in rows]


def read_target_rollout_paths(context: TransferContext) -> dict[str, Path]:
    with contextlib.closing(sqlite3.connect(read_only_uri(context.target_home / STATE_DATABASE), uri=True)) as connection:
        return {thread_id: Path(path) for thread_id, path in connection.execute("SELECT id, rollout_path FROM threads")}


def find_rollout(rollout_path: Path) -> Path | None:
    """The app compresses older rollouts to <name>.jsonl.zst but keeps the .jsonl path in its database."""
    for candidate in (rollout_path, Path(f"{rollout_path}{COMPRESSED_ROLLOUT_SUFFIX}")):
        if candidate.is_file():
            return candidate
    return None


def other_rollout_variant(path: Path) -> Path:
    if path.suffix == COMPRESSED_ROLLOUT_SUFFIX:
        return path.with_suffix("")
    return Path(f"{path}{COMPRESSED_ROLLOUT_SUFFIX}")


def check_rollouts(context: TransferContext, transferred_threads: list[dict[str, object]]) -> list[dict[str, object]]:
    """Return the threads that can be transferred, skipping those whose rollout no longer exists."""
    available_threads = []
    for thread in transferred_threads:
        recorded_path = Path(str(thread["rollout_path"]))
        source_rollout = find_rollout(recorded_path)
        if source_rollout is None:
            print(f"WARNING: skipped thread {thread['id']}, its rollout is missing: {recorded_path}")
            continue
        target_rollout = rebase_into_target(context, str(source_rollout))
        if target_rollout.exists() and not filecmp.cmp(source_rollout, target_rollout, shallow=False):
            raise TransferError(f"target already has a different file at {target_rollout}")
        available_threads.append(thread)
    return available_threads


def compare_rollouts(source_rollout: Path, target_rollout: Path) -> str:
    """How two copies of one rollout file relate: same, source_ahead, target_ahead or diverged."""
    if source_rollout.suffix == target_rollout.suffix and filecmp.cmp(source_rollout, target_rollout, shallow=False):
        return "same"
    source_bytes = read_rollout_bytes(source_rollout)
    target_bytes = read_rollout_bytes(target_rollout)
    if source_bytes == target_bytes:
        return "same"
    if source_bytes.startswith(target_bytes):
        return "source_ahead"
    if target_bytes.startswith(source_bytes):
        return "target_ahead"
    return "diverged"


def logical_history(head_path: Path, rollout_index: dict[str, Path]) -> dict[int, bytes]:
    """A thread's lines by ordinal: the history it was based on, cut at its base offset, plus its own lines."""
    history = {}
    for line_number, line in enumerate(line for line in read_rollout_bytes(head_path).split(b"\n") if line):
        ordinal_match = ORDINAL_FIELD.search(line[:300])
        history[int(ordinal_match[1]) if ordinal_match else line_number] = line
    base = read_history_base(head_path)
    if base is None:
        return history
    base_rollout_id, end_ordinal = base
    base_path = rollout_index.get(base_rollout_id)
    if base_path is None:
        raise TransferError(f"missing rollout {base_rollout_id} referenced by {head_path}")
    base_history = {
        ordinal: line for ordinal, line in logical_history(base_path, rollout_index).items() if ordinal < end_ordinal
    }
    return base_history | history


def compare_histories(context: TransferContext, source_head: Path, target_head: Path) -> str:
    """How a thread's whole history, base rollouts included, compares between the homes."""
    source_history = logical_history(source_head, index_rollouts((context.source_home,)))
    target_history = logical_history(target_head, index_rollouts((context.target_home,)))
    if any(source_history[ordinal] != line for ordinal, line in target_history.items() if ordinal in source_history):
        return "diverged"
    if target_history.keys() == source_history.keys():
        return "same"
    if target_history.keys() < source_history.keys():
        return "source_ahead"
    if source_history.keys() < target_history.keys():
        return "target_ahead"
    return "diverged"


def classify_existing_threads(
    context: TransferContext, existing_threads: list[dict[str, object]], target_rollout_paths: dict[str, Path]
) -> dict[str, list[dict[str, object]]]:
    """Sort threads that are already in the target by how their history compares with the source's."""
    groups: dict[str, list[dict[str, object]]] = {
        "same": [],
        "source_ahead": [],
        "target_ahead": [],
        "diverged": [],
        "source_missing": [],
    }
    for thread in existing_threads:
        source_rollout = find_rollout(Path(str(thread["rollout_path"])))
        if source_rollout is None:
            groups["source_missing"].append(thread)
            continue
        target_rollout = find_rollout(target_rollout_paths[str(thread["id"])])
        if target_rollout is None:
            # The target row exists but its rollout file is gone: the source copy repairs it.
            groups["source_ahead"].append(thread)
            continue
        try:
            relation = compare_histories(context, source_rollout, target_rollout)
        except TransferError as error:
            print(f"WARNING: thread {thread['id']}: cannot compare histories ({error})")
            relation = "diverged"
        groups[relation].append(thread)
    return groups


def back_up_replaced_file(context: TransferContext, target_path: Path) -> None:
    relative_path = context.relative_to_target(target_path)
    assert context.backup_directory is not None
    backup_path = context.backup_directory / REPLACED_BACKUP_DIRECTORY / relative_path
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(target_path, backup_path)
    context.replaced_files.append(relative_path)
    write_manifest(context)


def replace_rollouts(context: TransferContext, updated_threads: list[dict[str, object]]) -> None:
    """Bring the target up to the source's rollouts of each updated thread: its own and the ones it builds on."""
    for thread in updated_threads:
        recorded_path = Path(str(thread["rollout_path"]))
        for source_rollout in sorted(collect_rollout_lineage([recorded_path], (context.source_home,))):
            target_rollout = rebase_into_target(context, str(source_rollout))
            existing_variants = [
                path for path in (target_rollout, other_rollout_variant(target_rollout)) if path.exists()
            ]
            if existing_variants:
                relation = compare_rollouts(source_rollout, existing_variants[0])
                if relation == "diverged":
                    raise TransferError(
                        f"target has a different file at {existing_variants[0]} than the source's {source_rollout}"
                    )
                if relation in ("same", "target_ahead"):
                    continue
            context.handled_paths.add(target_rollout.relative_to(context.target_home))
            if context.apply:
                for existing_path in existing_variants:
                    back_up_replaced_file(context, existing_path)
                    existing_path.unlink()
                create_directories(context, target_rollout.parent)
                shutil.copy2(source_rollout, target_rollout)
                if target_rollout not in existing_variants:
                    context.created_files.append(context.relative_to_target(target_rollout))
            action = "updated" if existing_variants else "added"
            context.log(f"rollout {action}: {context.relative_to_target(target_rollout)}")


def new_uuid7() -> str:
    """A time-ordered UUID, like the app's own thread IDs."""
    random_bits = int.from_bytes(os.urandom(10), "big") & ((1 << 74) - 1)
    value = (int(time.time() * 1000) << 80) | (0x7 << 76) | ((random_bits >> 62) << 64) | (0b10 << 62)
    return str(uuid.UUID(int=value | (random_bits & ((1 << 62) - 1))))


def plan_duplicate(context: TransferContext, thread: dict[str, object]) -> Duplicate:
    """Plan a copy of a source thread under a new thread ID, with every rollout of its own renamed to match.

    Thread and rollout IDs are UUIDs of the same length, so replacing them inside a rollout keeps every
    byte offset that the history database and history_base refer to valid.
    """
    thread_id = str(thread["id"])
    head_path = find_rollout(Path(str(thread["rollout_path"])))
    assert head_path is not None
    new_id = new_uuid7()
    id_replacements = {thread_id: new_id}
    files = {}
    for source_rollout in sorted(collect_rollout_lineage([head_path], (context.source_home,))):
        file_name = ROLLOUT_FILE_NAME.fullmatch(source_rollout.name)
        if file_name is None or file_name["thread_id"].lower() != thread_id.lower():
            continue  # a rollout of another thread this one builds on: copied as it is
        new_name = source_rollout.name.removesuffix(COMPRESSED_ROLLOUT_SUFFIX).replace(file_name["thread_id"], new_id)
        if file_name["rollout_id"] is not None:
            new_rollout_id = new_uuid7()
            id_replacements[file_name["rollout_id"]] = new_rollout_id
            new_name = new_name.replace(file_name["rollout_id"], new_rollout_id)
        files[source_rollout] = rebase_into_target(context, str(source_rollout)).with_name(new_name)
        context.handled_paths.add(source_rollout.relative_to(context.source_home))
    if head_path not in files:
        raise TransferError(f"rollout {head_path.name} does not belong to thread {thread_id}")
    return Duplicate(new_id, files[head_path], files, id_replacements, f" (from {context.source_home.name})")


def write_duplicate_rollouts(context: TransferContext, duplicate: Duplicate) -> None:
    for source_rollout, target_rollout in duplicate.files.items():
        content = read_rollout_bytes(source_rollout)
        for old_id, new_id in duplicate.id_replacements.items():
            content = content.replace(old_id.encode(), new_id.encode())
        if context.apply:
            create_directories(context, target_rollout.parent)
            target_rollout.write_bytes(content)
            shutil.copystat(source_rollout, target_rollout)
            context.created_files.append(context.relative_to_target(target_rollout))
        context.log(f"rollout duplicated: {context.relative_to_target(target_rollout)}")


def read_row_pinned_thread_ids(connection: sqlite3.Connection) -> set[str]:
    """Threads pinned by their own row: is_pinned, or placed in the Pinned section."""
    columns = table_columns(connection, "main", "threads")
    pinned_ids = set()
    if "is_pinned" in columns:
        pinned_ids.update(row[0] for row in connection.execute("SELECT id FROM threads WHERE is_pinned"))
    if "thread_section_id" in columns:
        rows = connection.execute(
            "SELECT threads.id FROM threads JOIN thread_sections ON thread_sections.id = threads.thread_section_id "
            "WHERE thread_sections.name = ?",
            (PINNED_SECTION_NAME,),
        )
        pinned_ids.update(row[0] for row in rows)
    return pinned_ids


def read_home_pinned_thread_ids(home: Path, *, rows_only: bool = False) -> set[str]:
    with contextlib.closing(sqlite3.connect(read_only_uri(home / STATE_DATABASE), uri=True)) as connection:
        pinned_ids = read_row_pinned_thread_ids(connection)
    if rows_only:
        return pinned_ids
    raw_pinned = read_settings(home / SETTINGS_DATABASE).get(("global", "pinned-thread-ids"))
    if raw_pinned is not None:
        pinned_ids.update(json.loads(raw_pinned))
    return pinned_ids


def read_pinned_thread_ids(context: TransferContext) -> set[str]:
    return read_home_pinned_thread_ids(context.source_home)


def pins_moved_to_target(
    context: TransferContext,
    source_pinned_ids: set[str],
    copied_ids: set[str],
    existing_ids: set[str],
    target_pinned_before: set[str],
) -> set[str]:
    """Source-pinned threads that are (or, in a dry run, will be) pinned in the target after the transfer."""
    if context.apply:
        target_pinned = read_home_pinned_thread_ids(context.target_home)
    else:
        # A copied thread row brings its own pin; a thread already in the target keeps the target's.
        source_row_pinned = read_home_pinned_thread_ids(context.source_home, rows_only=True)
        target_pinned = set(target_pinned_before)
        for thread_id in copied_ids & source_row_pinned:
            duplicate = context.duplicates.get(thread_id)
            target_pinned.add(thread_id if duplicate is None else duplicate.new_id)
    moved = set()
    for thread_id in source_pinned_ids & (copied_ids | existing_ids):
        duplicate = context.duplicates.get(thread_id)
        if (thread_id if duplicate is None else duplicate.new_id) in target_pinned:
            moved.add(thread_id)
    return moved


def back_up_source_databases(context: TransferContext) -> None:
    if context.backup_directory is None:
        return
    for relative_path in SOURCE_BACKED_UP_DATABASES:
        source_path = context.source_home / relative_path
        if not source_path.exists():
            continue
        backup_path = context.backup_directory / SOURCE_BACKUP_DIRECTORY / relative_path
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        with (
            contextlib.closing(sqlite3.connect(read_only_uri(source_path), uri=True)) as source_connection,
            contextlib.closing(sqlite3.connect(backup_path)) as backup_connection,
        ):
            source_connection.backup(backup_connection)
        context.source_backed_up_files.append(relative_path)
    write_manifest(context)


def unpin_in_source(context: TransferContext, thread_ids: set[str]) -> None:
    """Unpin threads in the source home: clear their row pin and drop them from the pinned-thread settings."""
    if not thread_ids:
        return
    for thread_id in sorted(thread_ids):
        context.log(f"  {thread_id} unpinned in the source (pinned in the target)")
    settings_changes = []
    for (scope, key), raw_value in read_settings(context.source_home / SETTINGS_DATABASE).items():
        if key not in PINNED_THREAD_LIST_SETTINGS:
            continue
        try:
            value = json.loads(raw_value)
        except json.JSONDecodeError:
            continue
        if not isinstance(value, list):
            continue
        kept = [item for item in value if not (isinstance(item, str) and any(i in item for i in thread_ids))]
        if kept != value:
            settings_changes.append((json.dumps(kept, ensure_ascii=False, separators=(",", ":")), scope, key))
            context.log(f"source settings [{scope.split(':')[0]}] {key}: {len(value)} -> {len(kept)} entries")
    if not context.apply:
        return
    back_up_source_databases(context)
    with contextlib.closing(sqlite3.connect(context.source_home / STATE_DATABASE)) as connection:
        columns = table_columns(connection, "main", "threads")
        placeholders = ", ".join("?" for _ in thread_ids)
        ids = sorted(thread_ids)
        if "is_pinned" in columns:
            connection.execute(f"UPDATE threads SET is_pinned = 0 WHERE id IN ({placeholders})", ids)
        if "thread_section_id" in columns:
            cleared = ", ".join(
                f"{column} = NULL"
                for column in ("thread_section_id", "section_position", "section_entered_at_ms")
                if column in columns
            )
            connection.execute(
                f"UPDATE threads SET {cleared} WHERE id IN ({placeholders}) AND thread_section_id IN "
                "(SELECT id FROM thread_sections WHERE name = ?)",
                [*ids, PINNED_SECTION_NAME],
            )
        connection.commit()
    if settings_changes:
        with contextlib.closing(sqlite3.connect(context.source_home / SETTINGS_DATABASE)) as connection:
            connection.executemany("UPDATE settings SET value = ? WHERE scope = ? AND key = ?", settings_changes)
            connection.commit()


def add_spawned_thread_ids(context: TransferContext, thread_ids: set[str]) -> set[str]:
    with contextlib.closing(sqlite3.connect(read_only_uri(context.source_home / STATE_DATABASE), uri=True)) as connection:
        if not table_columns(connection, "main", "thread_spawn_edges"):
            return set(thread_ids)
        edges = connection.execute("SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges").fetchall()
    selected_ids = set(thread_ids)
    while True:
        child_ids = {child for parent, child in edges if parent in selected_ids} - selected_ids
        if not child_ids:
            return selected_ids
        selected_ids |= child_ids


def build_selection(context: TransferContext, threads: list[dict[str, object]]) -> Selection:
    selection = Selection(thread_ids={str(thread["id"]) for thread in threads})
    settings = read_settings(context.source_home / SETTINGS_DATABASE)
    assignments = json.loads(settings.get(("global", "thread-project-assignments"), "{}"))
    for thread_id, assignment in assignments.items():
        if thread_id in selection.thread_ids and "projectId" in assignment:
            selection.legacy_project_ids.add(assignment["projectId"])
    selection.app_server_project_ids = {str(thread["project_id"]) for thread in threads if thread.get("project_id")}
    for host_projects in json.loads(settings.get(("global", APP_SERVER_PROJECT_SETTING), "{}")).values():
        for legacy_project_id, app_server_project_id in host_projects.items():
            if legacy_project_id in selection.legacy_project_ids:
                selection.app_server_project_ids.add(app_server_project_id)
            if app_server_project_id in selection.app_server_project_ids:
                selection.legacy_project_ids.add(legacy_project_id)
    return selection


def read_rollout_bytes(path: Path) -> bytes:
    if path.suffix != COMPRESSED_ROLLOUT_SUFFIX:
        return path.read_bytes()
    try:
        from compression import zstd  # Python 3.14+

        return zstd.decompress(path.read_bytes())
    except ImportError:
        zstd_command = shutil.which("zstd")
        if zstd_command is None:
            raise TransferError("reading compressed rollouts needs Python 3.14+ or the zstd command") from None
        return subprocess.run([zstd_command, "-dc", str(path)], capture_output=True, check=True).stdout


def index_rollouts(homes: tuple[Path, ...]) -> dict[str, Path]:
    rollouts = {}
    for home in homes:
        for directory in ROLLOUT_DIRECTORIES:
            for path in sorted((home / directory).rglob("rollout-*.jsonl*"), reverse=True):
                match = ROLLOUT_FILE_NAME.fullmatch(path.name)
                if match is None or path.is_symlink() or not path.is_file():
                    continue
                if path.suffix == COMPRESSED_ROLLOUT_SUFFIX:
                    plain_path = path.with_suffix("")
                    if plain_path.is_file() and not plain_path.is_symlink():
                        path = plain_path
                rollout_id = match["rollout_id"] or match["thread_id"]
                rollouts.setdefault(rollout_id.lower(), path)
    return rollouts


def read_history_base(path: Path) -> tuple[str, int] | None:
    """The (rollout ID, end ordinal exclusive) this paginated rollout continues from, or None."""
    if path.suffix == COMPRESSED_ROLLOUT_SUFFIX:
        first_line = read_rollout_bytes(path).partition(b"\n")[0]
    else:
        with path.open("rb") as rollout_file:
            first_line = rollout_file.readline()
    try:
        metadata = json.loads(first_line)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise TransferError(f"invalid session metadata in {path}: {error}") from error
    if not isinstance(metadata, dict) or metadata.get("type") != "session_meta":
        raise TransferError(f"missing session metadata in {path}")
    payload = metadata.get("payload")
    if not isinstance(payload, dict):
        raise TransferError(f"invalid session metadata payload in {path}")
    base = payload.get("history_base")
    if base is None:
        return None
    # history_base.thread_id identifies an immutable rollout, not the thread's current rollout.
    rollout_id = base.get("thread_id") if isinstance(base, dict) else None
    if not isinstance(rollout_id, str) or re.fullmatch(ROLLOUT_IDENTIFIER, rollout_id) is None:
        raise TransferError(f"invalid history_base rollout ID in {path}")
    end_ordinal = base.get("end_ordinal_exclusive")
    return rollout_id.lower(), end_ordinal if isinstance(end_ordinal, int) else sys.maxsize


def read_base_rollout_id(path: Path) -> str | None:
    base = read_history_base(path)
    return None if base is None else base[0]


def collect_rollout_lineage(recorded_paths: Iterable[Path], homes: tuple[Path, ...]) -> set[Path]:
    collected = set()
    rollout_index = None
    for recorded_path in recorded_paths:
        path = find_rollout(recorded_path)
        lineage = set()
        while path is not None and path not in collected:
            if path in lineage:
                raise TransferError(f"cycle in paginated history lineage at {path}")
            lineage.add(path)
            base_rollout_id = read_base_rollout_id(path)
            if base_rollout_id is None:
                break
            if rollout_index is None:
                rollout_index = index_rollouts(homes)
            base_path = rollout_index.get(base_rollout_id)
            if base_path is None:
                raise TransferError(f"missing source rollout {base_rollout_id} referenced by {path}")
            path = base_path
        collected.update(lineage)
    return collected


def selected_file_filter(
    context: TransferContext, selection: Selection, recorded_paths: Iterable[Path]
) -> Callable[[Path], bool]:
    available_rollouts = collect_rollout_lineage(recorded_paths, (context.target_home, context.source_home))
    source_roots = (context.source_home, context.source_home.resolve())
    rollouts = {
        rebase_into_target(context, str(path)).relative_to(context.target_home)
        for path in available_rollouts
        if any(path.is_relative_to(root) for root in source_roots)
    }
    attachment_ids = set()
    for rollout in rollouts:
        attachment_ids.update(
            match.decode() for match in ATTACHMENT_REFERENCE.findall(read_rollout_bytes(context.source_home / rollout))
        )

    def include(relative_path: Path) -> bool:
        top_directory = relative_path.parts[0]
        if top_directory in ROLLOUT_DIRECTORIES:
            return relative_path in rollouts
        if top_directory == "attachments":
            return len(relative_path.parts) > 2 and relative_path.parts[1] in attachment_ids
        return any(part in selection.thread_ids for part in relative_path.parts)

    return include


def read_settings(path: Path) -> dict[tuple[str, str], str]:
    with contextlib.closing(sqlite3.connect(read_only_uri(path), uri=True)) as connection:
        return {(row[0], row[1]): row[2] for row in connection.execute("SELECT scope, key, value FROM settings")}


def read_owner_hash(settings: dict[tuple[str, str], str]) -> str | None:
    raw_owner = settings.get(("global", "electron-renderer-content-owner"))
    if raw_owner is None:
        return None
    owner = json.loads(raw_owner)
    if not isinstance(owner, str) or owner == SIGNED_OUT_OWNER:
        return None
    return owner


def read_settings_owners(context: TransferContext) -> tuple[str, str]:
    source_owner = read_owner_hash(read_settings(context.source_home / SETTINGS_DATABASE))
    target_owner = read_owner_hash(read_settings(context.target_home / SETTINGS_DATABASE))
    if source_owner is None or target_owner is None:
        raise TransferError("both homes must have been opened while signed in (no settings owner found)")
    return source_owner, target_owner


def create_backup(context: TransferContext) -> None:
    timestamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_directory = context.target_home.with_name(f"{context.target_home.name}.transfer-backup-{timestamp}")
    backup_directory.mkdir()
    context.backup_directory = backup_directory
    for relative_path in BACKED_UP_DATABASES:
        target_path = context.target_home / relative_path
        if not target_path.exists():
            context.absent_files.append(relative_path)
            continue
        backup_path = backup_directory / relative_path
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        with (
            contextlib.closing(sqlite3.connect(read_only_uri(target_path), uri=True)) as target_connection,
            contextlib.closing(sqlite3.connect(backup_path)) as backup_connection,
        ):
            target_connection.backup(backup_connection)
        context.backed_up_files.append(relative_path)
    for relative_path in BACKED_UP_FILES:
        target_path = context.target_home / relative_path
        if not target_path.exists():
            context.absent_files.append(relative_path)
            continue
        shutil.copy2(target_path, backup_directory / relative_path)
        context.backed_up_files.append(relative_path)
    write_manifest(context)
    print(f"Backed up target state to {backup_directory}")


def write_manifest(context: TransferContext) -> None:
    if context.backup_directory is None:
        return
    manifest = {
        "source_home": str(context.source_home),
        "target_home": str(context.target_home),
        "backed_up_files": context.backed_up_files,
        "absent_files": context.absent_files,
        "created_files": context.created_files,
        "created_directories": context.created_directories,
        "replaced_files": context.replaced_files,
        "source_backed_up_files": context.source_backed_up_files,
    }
    (context.backup_directory / "manifest.json").write_text(json.dumps(manifest, indent=2))


def create_directories(context: TransferContext, directory: Path) -> None:
    missing_directories = []
    while directory != context.target_home and not directory.exists():
        missing_directories.append(directory)
        directory = directory.parent
    for missing_directory in reversed(missing_directories):
        missing_directory.mkdir()
        context.created_directories.append(context.relative_to_target(missing_directory))


def rename_duplicated_thread_directories(context: TransferContext, relative_path: Path) -> Path:
    """Thread assets live in directories named after the thread; a duplicated thread's go to its new ID."""
    if relative_path.parts[0] in ROLLOUT_DIRECTORIES:
        return relative_path
    new_ids = {source_id: duplicate.new_id for source_id, duplicate in context.duplicates.items()}
    return Path(*(new_ids.get(part, part) for part in relative_path.parts))


def merge_directory_tree(
    context: TransferContext, directory_name: str, include: Callable[[Path], bool] | None = None
) -> None:
    source_directory = context.source_home / directory_name
    if not source_directory.is_dir():
        return
    copied_files = 0
    kept_files = 0
    if context.apply and include is None:
        create_directories(context, context.target_home / directory_name)
    for source_path in sorted(source_directory.rglob("*")):
        relative_path = source_path.relative_to(context.source_home)
        target_path = context.target_home / rename_duplicated_thread_directories(context, relative_path)
        if source_path.is_dir():
            if context.apply and include is None:
                create_directories(context, target_path)
            continue
        if include is not None and not include(relative_path):
            continue
        if relative_path in context.handled_paths:
            continue
        if target_path.exists():
            if not filecmp.cmp(source_path, target_path, shallow=False):
                print(f"WARNING: kept existing different target file {target_path}")
            kept_files += 1
            continue
        if directory_name in ROLLOUT_DIRECTORIES and other_rollout_variant(target_path).exists():
            kept_files += 1
            continue
        if context.apply:
            create_directories(context, target_path.parent)
            shutil.copy2(source_path, target_path)
            context.created_files.append(context.relative_to_target(target_path))
        copied_files += 1
    context.log(f"{directory_name}/: copied {copied_files} files, {kept_files} already present")


def merge_projects(connection: sqlite3.Connection, context: TransferContext) -> ProjectMapping:
    project_mapping = ProjectMapping()
    if not table_columns(connection, "source", "projects"):
        return project_mapping

    def roots_of(schema: str, project_id: str) -> tuple[str, ...]:
        rows = connection.execute(
            f"SELECT path FROM {schema}.project_roots WHERE project_id = ? ORDER BY position", (project_id,)
        )
        return tuple(row[0] for row in rows)

    target_project_by_roots = {
        roots_of("main", row[0]): row[0] for row in connection.execute("SELECT id FROM main.projects")
    }
    next_position = connection.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM main.projects").fetchone()[0]
    selection = context.selection
    for source_project in connection.execute("SELECT * FROM source.projects ORDER BY position").fetchall():
        project = dict(source_project)
        if selection is not None and project["id"] not in selection.app_server_project_ids:
            continue
        roots = roots_of("source", project["id"])
        project_mapping.root_paths.update(roots)
        existing_project_id = target_project_by_roots.get(roots)
        if existing_project_id is not None:
            project_mapping.app_server[project["id"]] = existing_project_id
            context.log(f"project {project['name']!r}: reusing target project {existing_project_id}")
            continue
        if connection.execute("SELECT 1 FROM main.projects WHERE id = ?", (project["id"],)).fetchone():
            raise TransferError(f"target project {project['id']} exists with different roots")
        project["position"] = next_position
        next_position += 1
        insert_row(connection, "projects", project)
        for position, root_path in enumerate(roots):
            insert_row(connection, "project_roots", {"project_id": project["id"], "position": position, "path": root_path})
        project_mapping.app_server[project["id"]] = project["id"]
        context.log(f"project {project['name']!r}: created with roots {list(roots)}")
    for key_row in connection.execute("SELECT * FROM source.project_idempotency_keys").fetchall():
        idempotency_key = dict(key_row)
        if selection is not None and idempotency_key["project_id"] not in project_mapping.app_server:
            continue
        idempotency_key["project_id"] = project_mapping.app_server.get(idempotency_key["project_id"], idempotency_key["project_id"])
        insert_row(connection, "project_idempotency_keys", idempotency_key)
    return project_mapping


def update_thread_row(connection: sqlite3.Connection, thread: dict[str, object]) -> int:
    """Overwrite an existing target thread row with the source's, keeping the target's own placement."""
    target_row = connection.execute("SELECT * FROM main.threads WHERE id = ?", (thread["id"],)).fetchone()
    if target_row is None:
        return 0
    for column in TARGET_OWNED_THREAD_COLUMNS:
        if column in target_row.keys() and (column != "project_id" or target_row[column] is not None):
            thread[column] = target_row[column]
    changed_columns = [column for column in thread if column != "id"]
    assignments = ", ".join(f"{quote_identifier(column)} = ?" for column in changed_columns)
    connection.execute(
        f"UPDATE main.threads SET {assignments} WHERE id = ?",
        [thread[column] for column in changed_columns] + [thread["id"]],
    )
    return 1


def merge_state_database(context: TransferContext, thread_ids: list[str]) -> ProjectMapping:
    connection = open_merge_connection(context.target_home / STATE_DATABASE, context.source_home / STATE_DATABASE)
    with contextlib.closing(connection):
        load_transfer_thread_ids(connection, thread_ids)
        load_thread_id_map(connection, context)
        with merge_transaction(connection, context):
            project_mapping = merge_projects(connection, context)
            threads = connection.execute(
                "SELECT * FROM source.threads WHERE id IN (SELECT id FROM temp.transfer_thread_ids)"
            ).fetchall()
            if threads:
                ensure_columns_compatible(connection, "threads", list(threads[0].keys()))
            copied_sections = 0
            copied_threads = 0
            updated_threads = 0
            for thread_row in threads:
                thread = dict(thread_row)
                thread["rollout_path"] = str(rebase_into_target(context, str(thread["rollout_path"])))
                if thread["project_id"] is not None:
                    thread["project_id"] = project_mapping.app_server.get(thread["project_id"], thread["project_id"])
                if thread["id"] in context.updated_thread_ids:
                    updated_threads += update_thread_row(connection, thread)
                    continue
                duplicate = context.duplicates.get(thread["id"])
                if duplicate is not None:
                    thread["id"] = duplicate.new_id
                    thread["rollout_path"] = str(duplicate.head_path)
                    if thread.get("name"):
                        thread["name"] = f"{thread['name']}{duplicate.title_suffix}"
                if thread["thread_section_id"] is not None:
                    section = connection.execute(
                        "SELECT * FROM source.thread_sections WHERE id = ?", (thread["thread_section_id"],)
                    ).fetchone()
                    if section is not None:
                        copied_sections += insert_row(connection, "thread_sections", dict(section))
                copied_threads += insert_row(connection, "threads", thread)
            context.log(
                f"{STATE_DATABASE}: threads +{copied_threads} ~{updated_threads}, thread_sections +{copied_sections}"
            )
            for table, thread_column in STATE_THREAD_TABLES:
                copied_rows = copy_thread_rows(connection, table, thread_column)
                if copied_rows:
                    context.log(f"{STATE_DATABASE}: {table} +{copied_rows}")
    return project_mapping


def thread_tables(connection: sqlite3.Connection, schema: str) -> list[str]:
    return [
        table
        for table in table_names(connection, schema)
        if table not in TRIGGER_MAINTAINED_TABLES and "thread_id" in table_columns(connection, schema, table)
    ]


def create_thread_database_from_source(
    context: TransferContext, source_path: Path, target_path: Path, thread_ids: list[str]
) -> None:
    with contextlib.closing(sqlite3.connect(read_only_uri(source_path), uri=True)) as source_connection:
        if not context.apply:
            load_transfer_thread_ids(source_connection, thread_ids)
            for table in thread_tables(source_connection, "main"):
                row_count = source_connection.execute(
                    f"SELECT COUNT(*) FROM {quote_identifier(table)} WHERE thread_id IN (SELECT id FROM temp.transfer_thread_ids)"
                ).fetchone()[0]
                context.log(f"{target_path.name}: would create with {table} {row_count} rows")
            return
        with contextlib.closing(sqlite3.connect(target_path)) as target_connection:
            source_connection.backup(target_connection)
            load_transfer_thread_ids(target_connection, thread_ids)
            for table in thread_tables(target_connection, "main"):
                target_connection.execute(
                    f"DELETE FROM {quote_identifier(table)} WHERE thread_id NOT IN (SELECT id FROM temp.transfer_thread_ids)"
                )
                row_count = target_connection.execute(f"SELECT COUNT(*) FROM {quote_identifier(table)}").fetchone()[0]
                context.log(f"{target_path.name}: created with {table} {row_count} rows")
            for source_id, duplicate in context.duplicates.items():
                for table in thread_tables(target_connection, "main"):
                    target_connection.execute(
                        f"UPDATE {quote_identifier(table)} SET thread_id = ? WHERE thread_id = ?",
                        (duplicate.new_id, source_id),
                    )
            target_connection.commit()


def merge_thread_database(context: TransferContext, file_name: str, thread_ids: list[str]) -> None:
    source_path = context.source_home / file_name
    target_path = context.target_home / file_name
    if not source_path.exists():
        return
    if not target_path.exists():
        create_thread_database_from_source(context, source_path, target_path, thread_ids)
        return
    connection = open_merge_connection(target_path, source_path)
    with contextlib.closing(connection):
        load_transfer_thread_ids(connection, thread_ids)
        load_thread_id_map(connection, context)
        # The thread history projection is tied to byte offsets in the rollout, so an updated thread's rows
        # must be replaced together with its rollout. The other databases only get missing rows.
        replaced_ids = context.updated_thread_ids if file_name == HISTORY_DATABASE else set()
        load_transfer_thread_ids(connection, replaced_ids, "replaced_thread_ids")
        with merge_transaction(connection, context):
            deleted_rows = {}
            for table in thread_tables(connection, "main"):
                if replaced_ids:
                    cursor = connection.execute(
                        f"DELETE FROM main.{quote_identifier(table)} "
                        "WHERE thread_id IN (SELECT id FROM temp.replaced_thread_ids)"
                    )
                    deleted_rows[table] = cursor.rowcount
            for table in thread_tables(connection, "source"):
                copied_rows = copy_thread_rows(connection, table, "thread_id")
                deleted = f" -{deleted_rows[table]}" if deleted_rows.get(table) else ""
                context.log(f"{file_name}: {table} +{copied_rows}{deleted}")


def merge_catalog(context: TransferContext, thread_ids: list[str], project_mapping: ProjectMapping) -> None:
    source_path = context.source_home / CATALOG_DATABASE
    target_path = context.target_home / CATALOG_DATABASE
    if not (source_path.exists() and target_path.exists()):
        context.log("app catalog: missing in source or target, the app rebuilds it on launch")
        return
    connection = open_merge_connection(target_path, source_path)
    with contextlib.closing(connection):
        load_transfer_thread_ids(connection, thread_ids)
        with merge_transaction(connection, context):
            sync_state = connection.execute(
                "SELECT observation_sequence FROM main.local_thread_catalog_sync_state WHERE host_id = ?",
                (LOCAL_CATALOG_HOST,),
            ).fetchone()
            copied_rows = 0
            if sync_state is None:
                context.log(
                    "WARNING: app catalog has no local host yet; the app's initial full scan "
                    "will skip threads with an empty preview (e.g. interrupted before the first message)"
                )
            else:
                catalog_rows = connection.execute(
                    "SELECT * FROM source.local_thread_catalog "
                    "WHERE host_id = ? AND thread_id IN (SELECT id FROM temp.transfer_thread_ids)",
                    (LOCAL_CATALOG_HOST,),
                ).fetchall()
                for catalog_row in catalog_rows:
                    catalog_entry = dict(catalog_row)
                    catalog_entry["observation_sequence"] = sync_state[0]
                    if catalog_entry["project_id"] is not None:
                        catalog_entry["project_id"] = project_mapping.app_server.get(
                            catalog_entry["project_id"], catalog_entry["project_id"]
                        )
                    duplicate = context.duplicates.get(catalog_entry["thread_id"])
                    if duplicate is not None:
                        catalog_entry["thread_id"] = duplicate.new_id
                        catalog_entry["display_title"] = f"{catalog_entry['display_title']}{duplicate.title_suffix}"
                    is_updated = catalog_entry["thread_id"] in context.updated_thread_ids
                    if is_updated:
                        target_entry = connection.execute(
                            "SELECT project_id FROM main.local_thread_catalog WHERE host_id = ? AND thread_id = ?",
                            (LOCAL_CATALOG_HOST, catalog_entry["thread_id"]),
                        ).fetchone()
                        if target_entry is not None and target_entry[0] is not None:
                            catalog_entry["project_id"] = target_entry[0]
                    copied_rows += insert_row(connection, "local_thread_catalog", catalog_entry, replace=is_updated)
            # No forced full reconcile: it would flag threads that thread/list hides (empty preview) as missing.
            context.log(f"app catalog: local_thread_catalog +{copied_rows}")


class SettingsMerger:
    def __init__(
        self,
        context: TransferContext,
        source_owner: str,
        target_owner: str,
        project_mapping: ProjectMapping,
    ) -> None:
        self.context = context
        self.source_owner = source_owner
        self.target_owner = target_owner
        self.project_mapping = project_mapping
        self.source_settings = read_settings(context.source_home / SETTINGS_DATABASE)
        self.target_settings = read_settings(context.target_home / SETTINGS_DATABASE)
        self.changes: dict[tuple[str, str], object] = {}

    def target_value(self, scope: str, key: str) -> object:
        if (scope, key) in self.changes:
            return self.changes[(scope, key)]
        raw_value = self.target_settings.get((scope, key))
        return None if raw_value is None else json.loads(raw_value)

    def set_value(self, scope: str, key: str, value: object) -> None:
        current_value = self.target_value(scope, key)
        if value == current_value:
            return
        if current_value is None and value in ({}, []):
            return
        self.changes[(scope, key)] = value

    def map_scope(self, scope: str) -> str | None:
        if scope in TRANSFERRED_SCOPES:
            return scope
        if scope == f"{OWNER_SCOPE_PREFIX}{self.source_owner}":
            return f"{OWNER_SCOPE_PREFIX}{self.target_owner}"
        return None

    def map_legacy_project(self, legacy_project_id: str) -> str:
        return self.project_mapping.legacy.get(legacy_project_id, legacy_project_id)

    def build_legacy_project_mapping(self) -> None:
        source_projects = self.source_value("global", "local-projects") or {}
        target_projects = self.target_value("global", "local-projects") or {}
        target_project_by_roots = {
            tuple(project.get("rootPaths", [])): legacy_project_id
            for legacy_project_id, project in target_projects.items()
        }
        selection = self.context.selection
        for legacy_project_id, project in source_projects.items():
            if selection is not None and legacy_project_id not in selection.legacy_project_ids:
                continue
            roots = tuple(project.get("rootPaths", []))
            self.project_mapping.root_paths.update(roots)
            self.project_mapping.legacy[legacy_project_id] = target_project_by_roots.get(roots, legacy_project_id)

    def source_value(self, scope: str, key: str) -> object:
        raw_value = self.source_settings.get((scope, key))
        return None if raw_value is None else json.loads(raw_value)

    def merge_dictionary(self, scope: str, key: str, source_value: dict, map_key: Callable[[str], str] = str) -> None:
        target_value = self.target_value(scope, key) or {}
        merged_value = {map_key(entry_key): entry_value for entry_key, entry_value in source_value.items()}
        updated_entries = {}
        if key in SOURCE_WINS_FOR_UPDATED_SETTINGS:
            updated_entries = {
                entry_key: entry_value
                for entry_key, entry_value in merged_value.items()
                if any(thread_id in entry_key for thread_id in self.context.updated_thread_ids)
            }
        merged_value.update(target_value)
        merged_value.update(updated_entries)
        self.set_value(scope, key, merged_value)

    def merge_list(self, scope: str, key: str, source_value: list, map_item: Callable[[str], str] = str) -> None:
        merged_value = list(self.target_value(scope, key) or [])
        for item in source_value:
            mapped_item = map_item(item)
            if mapped_item not in merged_value:
                merged_value.append(mapped_item)
        self.set_value(scope, key, merged_value)

    def merge_prompt_history(self, scope: str, key: str, source_value: dict) -> None:
        target_value = dict(self.target_value(scope, key) or {})
        for history_key, entries in source_value.items():
            if history_key == "global":
                continue
            target_value.setdefault(history_key, entries)
        target_global = target_value.get("global", [])
        target_markdown = {entry.get("markdown") for entry in target_global}
        source_global = [entry for entry in source_value.get("global", []) if entry.get("markdown") not in target_markdown]
        target_value["global"] = source_global + target_global
        self.set_value(scope, key, target_value)

    def merge_thread_project_assignments(self, scope: str, key: str, source_value: dict) -> None:
        mapped_value = {}
        for thread_id, assignment in source_value.items():
            mapped_assignment = dict(assignment)
            if mapped_assignment.get("projectKind") == "local" and "projectId" in mapped_assignment:
                mapped_assignment["projectId"] = self.map_legacy_project(mapped_assignment["projectId"])
            mapped_value[thread_id] = mapped_assignment
        self.merge_dictionary(scope, key, mapped_value)

    def merge_local_projects(self, scope: str, key: str, source_value: dict) -> None:
        target_value = dict(self.target_value(scope, key) or {})
        for legacy_project_id, project in source_value.items():
            if self.map_legacy_project(legacy_project_id) in target_value:
                continue
            target_value[legacy_project_id] = project
        self.set_value(scope, key, target_value)

    def merge_app_server_projects(self, scope: str, key: str, source_value: dict) -> None:
        source_projects = {}
        for host_key, projects in source_value.items():
            host_path = host_key.removeprefix("local:")
            if host_key.startswith("local:") and Path(host_path).resolve() == self.context.source_home.resolve():
                source_projects = projects
        target_value = dict(self.target_value(scope, key) or {})
        target_host_key = f"local:{self.context.target_home}"
        target_projects = dict(target_value.get(target_host_key, {}))
        for legacy_project_id, app_server_project_id in source_projects.items():
            target_projects.setdefault(
                self.map_legacy_project(legacy_project_id),
                self.project_mapping.app_server.get(app_server_project_id, app_server_project_id),
            )
        if not target_projects:
            return
        target_value[target_host_key] = target_projects
        self.set_value(scope, key, target_value)

    def narrow_to_selection(self, key: str, value: object) -> object:
        """Drop the parts of a source setting that belong to threads or projects outside the selection."""
        selection = self.context.selection
        if selection is None:
            return value
        projects = selection.legacy_project_ids
        if key.startswith(COPIED_IF_MISSING_SETTING_PREFIXES):
            return value if selection.mentions_thread(key) else None
        if key.startswith(PROJECT_EXPANDED_SETTING_PREFIX):
            return value if key.removeprefix(PROJECT_EXPANDED_SETTING_PREFIX) in projects else None
        if key in ("local-projects", "project-appearances"):
            return {entry_key: entry for entry_key, entry in value.items() if entry_key in projects}
        if key == "project-order":
            return [item for item in value if item in projects]
        if key == "unified-sidebar-project-order-v1":
            return [item for item in value if item.removeprefix(UNIFIED_PROJECT_ORDER_PREFIX) in projects]
        if key == APP_SERVER_PROJECT_SETTING:
            return {
                host: {legacy: app_id for legacy, app_id in host_projects.items() if legacy in projects}
                for host, host_projects in value.items()
            }
        if isinstance(value, dict):
            return {
                entry_key: entry
                for entry_key, entry in value.items()
                if selection.mentions_thread(entry_key) or selection.mentions_thread(entry)
            }
        if isinstance(value, list):
            return [item for item in value if selection.mentions_thread(item)]
        return value

    def merge_setting(self, source_scope: str, key: str, source_value: object) -> None:
        scope = self.map_scope(source_scope)
        if scope is None:
            return
        source_value = self.narrow_to_selection(key, source_value)
        if self.context.selection is not None and source_value in (None, {}, []):
            return
        if key in DICTIONARY_SETTINGS:
            self.merge_dictionary(scope, key, source_value)
            return
        if key in LIST_SETTINGS:
            self.merge_list(scope, key, source_value)
            return
        if key == "prompt-history":
            self.merge_prompt_history(scope, key, source_value)
            return
        if key == "thread-project-assignments":
            self.merge_thread_project_assignments(scope, key, source_value)
            return
        if key == "local-projects":
            self.merge_local_projects(scope, key, source_value)
            return
        if key == "project-appearances":
            self.merge_dictionary(scope, key, source_value, self.map_legacy_project)
            return
        if key == "project-order":
            self.merge_list(scope, key, source_value, self.map_legacy_project)
            return
        if key == "unified-sidebar-project-order-v1":
            self.merge_list(scope, key, source_value, self.map_unified_project_order_item)
            return
        if key == APP_SERVER_PROJECT_SETTING:
            self.merge_app_server_projects(scope, key, source_value)
            return
        if key.startswith(COPIED_IF_MISSING_SETTING_PREFIXES):
            self.copy_if_missing(scope, key, source_value)
            return
        if key.startswith(PROJECT_EXPANDED_SETTING_PREFIX):
            legacy_project_id = key.removeprefix(PROJECT_EXPANDED_SETTING_PREFIX)
            mapped_key = f"{PROJECT_EXPANDED_SETTING_PREFIX}{self.map_legacy_project(legacy_project_id)}"
            self.copy_if_missing(scope, mapped_key, source_value)
            return
        owner_value_name = self.owner_value_name(key)
        if owner_value_name in OWNER_VALUE_DICTIONARY_SETTINGS:
            self.merge_dictionary(scope, f"{OWNER_VALUE_PREFIX}{owner_value_name}:{self.target_owner}", source_value)

    def owner_value_name(self, key: str) -> str | None:
        owner_suffix = f":{self.source_owner}"
        if not (key.startswith(OWNER_VALUE_PREFIX) and key.endswith(owner_suffix)):
            return None
        return key.removeprefix(OWNER_VALUE_PREFIX).removesuffix(owner_suffix)

    def map_unified_project_order_item(self, item: str) -> str:
        if not item.startswith(UNIFIED_PROJECT_ORDER_PREFIX):
            return item
        return f"{UNIFIED_PROJECT_ORDER_PREFIX}{self.map_legacy_project(item.removeprefix(UNIFIED_PROJECT_ORDER_PREFIX))}"

    def copy_if_missing(self, scope: str, key: str, source_value: object) -> None:
        if self.target_value(scope, key) is not None:
            return
        self.set_value(scope, key, source_value)

    def map_duplicated_thread_ids(self, text: str) -> str:
        for source_id, duplicate in self.context.duplicates.items():
            text = text.replace(source_id, duplicate.new_id)
        return text

    def merge(self) -> None:
        self.build_legacy_project_mapping()
        for (source_scope, key), raw_value in sorted(self.source_settings.items()):
            if self.context.duplicates and key.startswith(CLIENT_THREAD_ID_SETTING_PREFIX):
                # A client ID identifies one thread; the duplicate must not share the original's.
                if any(source_id in key for source_id in self.context.duplicates):
                    continue
            try:
                source_value = json.loads(self.map_duplicated_thread_ids(raw_value))
            except json.JSONDecodeError:
                continue
            self.merge_setting(source_scope, self.map_duplicated_thread_ids(key), source_value)

    def write(self) -> None:
        for (scope, key), value in sorted(self.changes.items()):
            previous_value = self.target_value_before_merge(scope, key)
            description = "new" if previous_value is None else "merged"
            if isinstance(value, (dict, list)):
                previous_size = len(previous_value) if isinstance(previous_value, (dict, list)) else 0
                description = f"{description}, {previous_size} -> {len(value)} entries"
            self.context.log(f"settings [{scope.split(':')[0]}] {key}: {description}")
        if not self.context.apply or not self.changes:
            return
        target_path = self.context.target_home / SETTINGS_DATABASE
        with contextlib.closing(sqlite3.connect(target_path)) as connection:
            connection.executemany(
                "INSERT INTO settings (scope, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT (scope, key) DO UPDATE SET value = excluded.value",
                [
                    (scope, key, json.dumps(value, ensure_ascii=False, separators=(",", ":")))
                    for (scope, key), value in self.changes.items()
                ],
            )
            connection.commit()

    def target_value_before_merge(self, scope: str, key: str) -> object:
        raw_value = self.target_settings.get((scope, key))
        return None if raw_value is None else json.loads(raw_value)


def toml_literal(value: object) -> str | None:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return None


def merge_config(context: TransferContext, relevant_paths: set[str]) -> None:
    source_path = context.source_home / "config.toml"
    target_path = context.target_home / "config.toml"
    if not source_path.exists():
        return
    source_projects = tomllib.loads(source_path.read_text()).get("projects", {})
    target_text = target_path.read_text() if target_path.exists() else ""
    target_projects = tomllib.loads(target_text).get("projects", {})
    blocks = []
    for project_path, project_settings in source_projects.items():
        if project_path not in relevant_paths or project_path in target_projects:
            continue
        lines = [f"[projects.{json.dumps(project_path, ensure_ascii=False)}]"]
        for setting_key, setting_value in project_settings.items():
            literal = toml_literal(setting_value)
            if literal is None:
                print(f"WARNING: skipped non-scalar config value projects.{project_path}.{setting_key}")
                continue
            toml_key = setting_key if BARE_TOML_KEY.fullmatch(setting_key) else json.dumps(setting_key)
            lines.append(f"{toml_key} = {literal}")
        blocks.append("\n".join(lines))
        context.log(f"config.toml: add [projects.{json.dumps(project_path)}] {dict(project_settings)}")
    if not blocks:
        context.log("config.toml: no project trust entries to add")
        return
    separator = "" if not target_text or target_text.endswith("\n") else "\n"
    merged_text = f"{target_text}{separator}\n" + "\n\n".join(blocks) + "\n"
    tomllib.loads(merged_text)
    if context.apply:
        target_path.write_text(merged_text)


def merge_session_index(context: TransferContext, source_thread_ids: set[str]) -> None:
    source_path = context.source_home / "session_index.jsonl"
    target_path = context.target_home / "session_index.jsonl"
    if not source_path.exists():
        return
    target_lines = [line for line in target_path.read_text().splitlines() if line.strip()] if target_path.exists() else []
    # An updated thread's entries are replaced by the source's, which are newer.
    kept_lines = [line for line in target_lines if json.loads(line)["id"] not in context.updated_thread_ids]
    target_ids = {json.loads(line)["id"] for line in kept_lines}
    appended_lines = []
    for line in source_path.read_text().splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        thread_id = entry.get("id")
        duplicate = context.duplicates.get(thread_id)
        if duplicate is not None:
            entry["id"] = duplicate.new_id
            if entry.get("thread_name"):
                entry["thread_name"] = f"{entry['thread_name']}{duplicate.title_suffix}"
            appended_lines.append(json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
        elif thread_id in source_thread_ids and thread_id not in target_ids:
            appended_lines.append(line)
    removed_lines = len(target_lines) - len(kept_lines)
    context.log(f"session_index.jsonl: +{len(appended_lines)} -{removed_lines} lines")
    if not context.apply or not (appended_lines or removed_lines):
        return
    kept_text = "\n".join(kept_lines) + "\n" if kept_lines else ""
    appended_text = "\n".join(appended_lines) + "\n" if appended_lines else ""
    target_path.write_text(kept_text + appended_text)


def read_recorded_duplicates(context: TransferContext) -> dict[str, str]:
    """Source thread ID -> ID of its copy in the target, from earlier runs from the same source home."""
    path = context.target_home / DUPLICATES_FILE
    if not path.exists():
        return {}
    return json.loads(path.read_text()).get(str(context.source_home), {})


def record_duplicates(context: TransferContext) -> None:
    if not context.duplicates:
        return
    path = context.target_home / DUPLICATES_FILE
    recorded = json.loads(path.read_text()) if path.exists() else {}
    recorded.setdefault(str(context.source_home), {}).update(
        {source_id: duplicate.new_id for source_id, duplicate in context.duplicates.items()}
    )
    path.write_text(json.dumps(recorded, indent=2) + "\n")


def verify(context: TransferContext, transferred_threads: list[dict[str, object]]) -> None:
    problems = []
    with contextlib.closing(sqlite3.connect(read_only_uri(context.target_home / STATE_DATABASE), uri=True)) as connection:
        for thread in transferred_threads:
            row = connection.execute("SELECT rollout_path FROM threads WHERE id = ?", (thread["id"],)).fetchone()
            if row is None:
                problems.append(f"thread {thread['id']} missing from target")
                continue
            rollout_path = find_rollout(Path(row[0]))
            if rollout_path is None or not rollout_path.is_relative_to(context.target_home):
                problems.append(f"thread {thread['id']} rollout path invalid: {row[0]}")
                continue
            if thread["id"] in context.updated_thread_ids:
                source_rollout = find_rollout(Path(str(thread["rollout_path"])))
                if source_rollout is None or not filecmp.cmp(source_rollout, rollout_path, shallow=False):
                    problems.append(f"thread {thread['id']} updated rollout differs from the source")
                    continue
            if rollout_path.suffix == COMPRESSED_ROLLOUT_SUFFIX:
                source_rollout = context.source_home / rollout_path.relative_to(context.target_home)
                if not (source_rollout.is_file() and filecmp.cmp(source_rollout, rollout_path, shallow=False)):
                    problems.append(f"thread {thread['id']} compressed rollout differs from the source")
                continue
            with rollout_path.open() as rollout_file:
                if str(thread["id"]) not in rollout_file.readline():
                    problems.append(f"thread {thread['id']} rollout does not start with its session metadata")
    if context.selection is not None:
        target_rollout_paths = read_target_rollout_paths(context)
        collect_rollout_lineage(
            (path for thread_id, path in target_rollout_paths.items() if thread_id in context.selection.thread_ids),
            (context.target_home,),
        )
    for relative_path in BACKED_UP_DATABASES:
        database_path = context.target_home / relative_path
        if not database_path.exists():
            continue
        with contextlib.closing(sqlite3.connect(read_only_uri(database_path), uri=True)) as connection:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            problems.append(f"{relative_path} integrity_check: {integrity}")
    if problems:
        raise TransferError("verification failed:\n  " + "\n  ".join(problems))
    print(f"Verified {len(transferred_threads)} threads and database integrity in {context.target_home}")


def transfer(context: TransferContext) -> None:
    ensure_app_closed(strict=context.apply)
    validate_homes(context)
    source_owner, target_owner = read_settings_owners(context)
    source_threads = read_source_threads(context)
    target_rollout_paths = read_target_rollout_paths(context)
    source_pinned_ids = read_pinned_thread_ids(context) & {str(thread["id"]) for thread in source_threads}
    target_pinned_before = read_home_pinned_thread_ids(context.target_home)
    wanted_threads = source_threads
    if context.pinned_only:
        pinned_ids = source_pinned_ids
        if not pinned_ids:
            raise TransferError("the source home has no pinned threads")
        selected_ids = add_spawned_thread_ids(context, pinned_ids)
        wanted_threads = [thread for thread in source_threads if thread["id"] in selected_ids]
        context.log(f"pinned only: {len(pinned_ids)} pinned threads, {len(wanted_threads) - len(pinned_ids)} spawned by them")
        for thread in wanted_threads:
            if thread["id"] in pinned_ids and thread["id"] in target_rollout_paths:
                pin_note = "" if thread["id"] in target_pinned_before else ", so it stays pinned in the source"
                context.log(f"  {thread['id']} is already in the target, its pin state there is left as is{pin_note}")
    new_threads = [thread for thread in wanted_threads if thread["id"] not in target_rollout_paths]
    existing_threads = [thread for thread in wanted_threads if thread["id"] in target_rollout_paths]
    existing_groups = classify_existing_threads(context, existing_threads, target_rollout_paths)
    updated_threads = existing_groups["source_ahead"]
    context.updated_thread_ids = {str(thread["id"]) for thread in updated_threads}
    recorded_duplicates = read_recorded_duplicates(context)
    already_duplicated = [
        thread
        for thread in existing_groups["diverged"]
        if recorded_duplicates.get(str(thread["id"])) in target_rollout_paths
    ]
    duplicated_threads = [thread for thread in existing_groups["diverged"] if thread not in already_duplicated]
    context.duplicates = {str(thread["id"]): plan_duplicate(context, thread) for thread in duplicated_threads}
    transferred_threads = check_rollouts(context, new_threads)
    transferred_thread_ids = [str(thread["id"]) for thread in transferred_threads]
    skipped_ids = {str(thread["id"]) for thread in new_threads} - set(transferred_thread_ids)
    available_threads = [thread for thread in wanted_threads if str(thread["id"]) not in skipped_ids]
    if context.pinned_only:
        context.selection = build_selection(context, available_threads)
        context.selection.thread_ids |= {duplicate.new_id for duplicate in context.duplicates.values()}
    context.log(
        f"{len(wanted_threads)} source threads, {len(existing_threads)} already in target "
        f"({len(existing_groups['same'])} identical, {len(updated_threads)} to update, "
        f"{len(existing_groups['target_ahead'])} newer in target, {len(existing_groups['diverged'])} diverged "
        f"-> {len(duplicated_threads)} to duplicate), "
        f"{len(skipped_ids)} skipped, {len(transferred_threads)} to transfer"
    )
    for thread in transferred_threads:
        archived = " (archived)" if thread["archived"] else ""
        label = thread["name"] or thread["title"] or ""
        context.log(f"  {thread['id']}  {label!s:.60}{archived}")
    for thread in updated_threads:
        label = thread["name"] or thread["title"] or ""
        context.log(f"  {thread['id']}  {label!s:.60} (update: source history extends the target's)")
    for thread in existing_groups["target_ahead"]:
        context.log(f"  {thread['id']} left as is: the target already has more history than the source")
    for thread in duplicated_threads:
        duplicate = context.duplicates[str(thread["id"])]
        label = thread["name"] or thread["title"] or ""
        context.log(
            f"  {thread['id']}  {label!s:.60} (duplicate as {duplicate.new_id}: "
            "the histories differ between source and target)"
        )
    for thread in already_duplicated:
        context.log(
            f"  {thread['id']} left as is: already duplicated as {recorded_duplicates[str(thread['id'])]} by an earlier run"
        )
    for thread in existing_groups["source_missing"]:
        print(f"WARNING: thread {thread['id']} left as is, its source rollout is missing")
    include_file = None
    if context.selection is not None:
        recorded_paths = (
            Path(str(thread["rollout_path"]))
            if str(thread["id"]) in context.updated_thread_ids
            else target_rollout_paths.get(str(thread["id"]), Path(str(thread["rollout_path"])))
            for thread in available_threads
        )
        include_file = selected_file_filter(context, context.selection, recorded_paths)
    if context.apply:
        create_backup(context)
    written_thread_ids = transferred_thread_ids + sorted(context.updated_thread_ids) + sorted(context.duplicates)
    try:
        replace_rollouts(context, updated_threads)
        for duplicate in context.duplicates.values():
            write_duplicate_rollouts(context, duplicate)
        for directory_name in (*ROLLOUT_DIRECTORIES, *THREAD_ASSET_DIRECTORIES):
            merge_directory_tree(context, directory_name, include_file)
        project_mapping = merge_state_database(context, written_thread_ids)
        for file_name in (HISTORY_DATABASE, *AUXILIARY_THREAD_DATABASES):
            merge_thread_database(context, file_name, written_thread_ids)
        merge_catalog(context, written_thread_ids, project_mapping)
        settings_merger = SettingsMerger(context, source_owner, target_owner, project_mapping)
        settings_merger.merge()
        settings_merger.write()
        relevant_paths = project_mapping.root_paths | {
            str(thread["cwd"]) for thread in (*transferred_threads, *updated_threads, *duplicated_threads)
        }
        merge_config(context, relevant_paths)
        merge_session_index(context, {str(thread["id"]) for thread in available_threads})
        if context.apply:
            record_duplicates(context)
    finally:
        write_manifest(context)
    copied_ids = set(transferred_thread_ids) | set(context.duplicates)
    existing_ids = {str(thread["id"]) for thread in existing_threads}
    if not context.apply:
        if not context.keep_source_pins:
            unpin_in_source(
                context, pins_moved_to_target(context, source_pinned_ids, copied_ids, existing_ids, target_pinned_before)
            )
        print("Dry run complete. Re-run with --apply to write.")
        return
    duplicated_rows = [{**thread, "id": context.duplicates[str(thread["id"])].new_id} for thread in duplicated_threads]
    verify(context, [*transferred_threads, *updated_threads, *duplicated_rows])
    if not context.keep_source_pins:
        try:
            unpin_in_source(
                context, pins_moved_to_target(context, source_pinned_ids, copied_ids, existing_ids, target_pinned_before)
            )
        finally:
            write_manifest(context)
    print(f"Restore with: {Path(sys.argv[0]).name} --target {context.target_home} --restore {context.backup_directory}")


def remove_database_files(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def restore(backup_directory: Path, target_home: Path) -> None:
    ensure_app_closed(strict=True)
    manifest = json.loads((backup_directory / "manifest.json").read_text())
    if Path(manifest["target_home"]) != target_home:
        raise TransferError(f"backup belongs to {manifest['target_home']}, not {target_home}")
    for relative_path in manifest["created_files"]:
        (target_home / relative_path).unlink(missing_ok=True)
    for relative_path in sorted(manifest["created_directories"], key=len, reverse=True):
        with contextlib.suppress(OSError):
            (target_home / relative_path).rmdir()
    for relative_path in manifest.get("replaced_files", []):
        shutil.copy2(backup_directory / REPLACED_BACKUP_DIRECTORY / relative_path, target_home / relative_path)
    for relative_path in manifest["absent_files"]:
        remove_database_files(target_home / relative_path)
    for relative_path in manifest["backed_up_files"]:
        target_path = target_home / relative_path
        if relative_path in BACKED_UP_DATABASES:
            remove_database_files(target_path)
        shutil.copy2(backup_directory / relative_path, target_path)
    print(f"Restored {target_home} from {backup_directory}")
    source_home = Path(manifest["source_home"])
    for relative_path in manifest.get("source_backed_up_files", []):
        source_path = source_home / relative_path
        remove_database_files(source_path)
        shutil.copy2(backup_directory / SOURCE_BACKUP_DIRECTORY / relative_path, source_path)
    if manifest.get("source_backed_up_files"):
        print(f"Restored the pins of {source_home} from {backup_directory}")


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, help="CODEX_HOME to copy threads from")
    parser.add_argument("--target", type=Path, required=True, help="CODEX_HOME to copy threads into")
    parser.add_argument("--pinned-only", action="store_true", help="copy only pinned threads and their subagent threads")
    parser.add_argument(
        "--keep-source-pins",
        action="store_true",
        help="leave transferred pinned threads pinned in the source too (default: unpin them there)",
    )
    parser.add_argument("--apply", action="store_true", help="write changes (default is a dry run)")
    parser.add_argument("--restore", type=Path, metavar="BACKUP_DIRECTORY", help="undo a previous --apply run")
    arguments = parser.parse_args()
    if arguments.restore is None and arguments.source is None:
        parser.error("--source is required unless --restore is given")
    return arguments


def main() -> int:
    arguments = parse_arguments()
    target_home = arguments.target.expanduser().absolute()
    try:
        if arguments.restore is not None:
            restore(arguments.restore.expanduser().absolute(), target_home)
            return 0
        context = TransferContext(
            source_home=arguments.source.expanduser().absolute(),
            target_home=target_home,
            apply=arguments.apply,
            pinned_only=arguments.pinned_only,
            keep_source_pins=arguments.keep_source_pins,
        )
        transfer(context)
    except TransferError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

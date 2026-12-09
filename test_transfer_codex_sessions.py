import json
import shutil
import sqlite3
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from transfer_codex_sessions import (
    Selection,
    TransferContext,
    TransferError,
    collect_rollout_lineage,
    Duplicate,
    compare_histories,
    compare_rollouts,
    merge_directory_tree,
    new_uuid7,
    pins_moved_to_target,
    read_home_pinned_thread_ids,
    restore,
    unpin_in_source,
    plan_duplicate,
    rename_duplicated_thread_directories,
    replace_rollouts,
    write_duplicate_rollouts,
    selected_file_filter,
)


PINNED_THREAD_ID = "00000000-0000-0000-0000-000000000001"
ORIGINAL_THREAD_ID = "00000000-0000-0000-0000-000000000002"
REVERTED_ROLLOUT_ID = "00000000-0000-0000-0000-000000000003"
ATTACHMENT_ID = "00000000-0000-0000-0000-000000000004"
UNRELATED_THREAD_ID = "00000000-0000-0000-0000-000000000005"


class PinnedRolloutTransferTests(unittest.TestCase):
    def setUp(self):
        temporary_directory = tempfile.TemporaryDirectory(prefix=".tmp_transfer-tests-")
        self.addCleanup(temporary_directory.cleanup)
        root = Path(temporary_directory.name)
        self.source_home = root / "source"
        self.target_home = root / "target"
        self.target_home.mkdir()
        self.context = TransferContext(self.source_home, self.target_home, apply=True, pinned_only=True)
        self.selection = Selection({PINNED_THREAD_ID})

    def write_rollout(self, directory, thread_id, *, rollout_id=None, base_rollout_id=None, attachment=False):
        identifiers = thread_id if rollout_id is None else f"{thread_id}_{rollout_id}"
        path = self.source_home / directory / f"rollout-2026-11-30T13-12-10-{identifiers}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        metadata = {"id": thread_id, "history_mode": "paginated"}
        if base_rollout_id is not None:
            metadata["history_base"] = {
                "thread_id": base_rollout_id,
                "end_ordinal_exclusive": 1,
                "end_byte_offset": 1,
            }
        lines = [json.dumps({"type": "session_meta", "payload": metadata})]
        if attachment:
            lines.append(json.dumps({"type": "response_item", "payload": f"attachments/{ATTACHMENT_ID}/image.png"}))
        path.write_text("\n".join(lines) + "\n")
        return path

    def copy_selected_files(self, recorded_path):
        include_file = selected_file_filter(self.context, self.selection, [recorded_path])
        for directory in ("sessions", "archived_sessions", "attachments"):
            merge_directory_tree(self.context, directory, include_file)

    def target_path(self, source_path):
        return self.target_home / source_path.relative_to(self.source_home)

    def test_pinned_rollout_copies_transitive_history_and_its_attachments(self):
        original = self.write_rollout("archived_sessions", ORIGINAL_THREAD_ID, attachment=True)
        reverted = self.write_rollout(
            "sessions/2026/11/30",
            ORIGINAL_THREAD_ID,
            rollout_id=REVERTED_ROLLOUT_ID,
            base_rollout_id=ORIGINAL_THREAD_ID,
        )
        pinned = self.write_rollout("sessions/2026/11/30", PINNED_THREAD_ID, base_rollout_id=REVERTED_ROLLOUT_ID)
        unrelated = self.write_rollout("sessions/2026/11/30", UNRELATED_THREAD_ID)
        attachment = self.source_home / "attachments" / ATTACHMENT_ID / "image.png"
        attachment.parent.mkdir(parents=True)
        attachment.write_bytes(b"attachment")

        self.copy_selected_files(pinned)

        for path in (original, reverted, pinned, attachment):
            self.assertEqual(self.target_path(path).read_bytes(), path.read_bytes())
        self.assertFalse(self.target_path(unrelated).exists())
        self.assertEqual(
            collect_rollout_lineage([self.target_path(pinned)], (self.target_home,)),
            {self.target_path(path) for path in (original, reverted, pinned)},
        )

    def test_rerun_repairs_existing_pinned_rollout_without_overwriting_it(self):
        original = self.write_rollout("sessions/2026/11/30", PINNED_THREAD_ID)
        reverted = self.write_rollout(
            "sessions/2026/11/30", PINNED_THREAD_ID, rollout_id=REVERTED_ROLLOUT_ID, base_rollout_id=PINNED_THREAD_ID
        )
        existing = self.target_path(reverted)
        existing.parent.mkdir(parents=True)
        shutil.copy2(reverted, existing)
        with existing.open("a") as rollout_file:
            rollout_file.write(json.dumps({"type": "response_item", "payload": "target-only content"}) + "\n")
        existing_bytes = existing.read_bytes()

        self.copy_selected_files(existing)
        self.copy_selected_files(existing)

        self.assertEqual(existing.read_bytes(), existing_bytes)
        self.assertEqual(self.target_path(original).read_bytes(), original.read_bytes())
        self.assertEqual(self.context.created_files, [self.context.relative_to_target(self.target_path(original))])

    def test_missing_ancestor_in_both_homes_fails_before_copying_the_leaf(self):
        pinned = self.write_rollout("sessions/2026/11/30", PINNED_THREAD_ID, base_rollout_id=ORIGINAL_THREAD_ID)

        with self.assertRaisesRegex(TransferError, f"missing source rollout {ORIGINAL_THREAD_ID}"):
            self.copy_selected_files(pinned)

        self.assertFalse(self.target_path(pinned).exists())

    def test_compare_rollouts_tells_extension_from_divergence(self):
        source = self.source_home / "source.jsonl"
        target = self.source_home / "target.jsonl"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"one\ntwo\nthree\n")
        for target_bytes, expected in (
            (b"one\ntwo\nthree\n", "same"),
            (b"one\ntwo\n", "source_ahead"),
            (b"one\ntwo\nthree\nfour\n", "target_ahead"),
            (b"one\nTWO\n", "diverged"),
        ):
            target.write_bytes(target_bytes)
            self.assertEqual(compare_rollouts(source, target), expected, target_bytes)

    def test_replace_rollouts_backs_up_the_old_file_and_overwrites_it(self):
        source = self.write_rollout("sessions/2026/11/30", PINNED_THREAD_ID)
        with source.open("a") as rollout_file:
            rollout_file.write(json.dumps({"type": "response_item", "payload": "newer"}) + "\n")
        old_content = source.read_bytes().split(b"\n", 1)[0] + b"\n"
        existing = self.target_path(source)
        existing.parent.mkdir(parents=True)
        existing.write_bytes(old_content)
        self.context.backup_directory = self.target_home.parent / "backup"
        self.context.backup_directory.mkdir()

        replace_rollouts(self.context, [{"id": PINNED_THREAD_ID, "rollout_path": str(source)}])

        relative_path = self.context.relative_to_target(existing)
        self.assertEqual(existing.read_bytes(), source.read_bytes())
        self.assertEqual((self.context.backup_directory / "replaced" / relative_path).read_bytes(), old_content)
        self.assertEqual(self.context.replaced_files, [relative_path])
        self.assertEqual(self.context.created_files, [])

    def write_history(self, home, path, lines, history_base=None):
        """A rollout whose lines carry consecutive ordinals starting at first_ordinal (or 0)."""
        first_ordinal, entries = lines
        metadata = {"id": PINNED_THREAD_ID}
        if history_base is not None:
            metadata["history_base"] = history_base
        records = [{"ordinal": first_ordinal, "type": "session_meta", "payload": metadata}]
        records += [
            {"ordinal": first_ordinal + 1 + number, "type": "event_msg", "payload": {"text": text, "thread_id": PINNED_THREAD_ID}}
            for number, text in enumerate(entries)
        ]
        file_path = home / path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("".join(json.dumps(record, separators=(",", ":")) + "\n" for record in records))
        return file_path

    def test_paginated_source_that_builds_on_a_longer_base_extends_a_shorter_target(self):
        name = f"sessions/rollout-2026-11-30T13-12-10-{PINNED_THREAD_ID}.jsonl"
        target_head = self.write_history(self.target_home, name, (0, ["a", "b"]))
        # The source kept going (a, b, c, d), then branched off after ordinal 3 with a new rollout.
        self.write_history(self.source_home, name, (0, ["a", "b", "c", "d"]))
        source_head = self.write_history(
            self.source_home,
            f"sessions/rollout-2026-12-01T13-12-10-{PINNED_THREAD_ID}_{REVERTED_ROLLOUT_ID}.jsonl",
            (4, ["e"]),
            {"thread_id": PINNED_THREAD_ID, "end_ordinal_exclusive": 4, "end_byte_offset": 1},
        )

        self.assertEqual(compare_histories(self.context, source_head, target_head), "source_ahead")
        self.assertEqual(compare_histories(self.context, target_head, source_head), "target_ahead")

    def test_histories_that_continued_differently_diverge(self):
        name = f"sessions/rollout-2026-11-30T13-12-10-{PINNED_THREAD_ID}.jsonl"
        target_head = self.write_history(self.target_home, name, (0, ["a", "b", "target"]))
        source_head = self.write_history(self.source_home, name, (0, ["a", "b", "source"]))

        self.assertEqual(compare_histories(self.context, source_head, target_head), "diverged")

    def test_duplicate_gets_a_new_thread_id_everywhere_in_its_rollouts(self):
        base = self.write_history(
            self.source_home, f"sessions/rollout-2026-11-30T13-12-10-{PINNED_THREAD_ID}.jsonl", (0, ["a", "b"])
        )
        head = self.write_history(
            self.source_home,
            f"sessions/rollout-2026-12-01T13-12-10-{PINNED_THREAD_ID}_{REVERTED_ROLLOUT_ID}.jsonl",
            (3, ["c"]),
            {"thread_id": PINNED_THREAD_ID, "end_ordinal_exclusive": 3, "end_byte_offset": 1},
        )

        duplicate = plan_duplicate(self.context, {"id": PINNED_THREAD_ID, "rollout_path": str(head)})
        self.context.duplicates[PINNED_THREAD_ID] = duplicate
        write_duplicate_rollouts(self.context, duplicate)

        uuid_pattern = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
        self.assertRegex(duplicate.new_id, uuid_pattern)
        self.assertNotEqual(duplicate.new_id, PINNED_THREAD_ID)
        self.assertEqual(set(duplicate.files), {base, head})
        new_head, new_base = duplicate.files[head], duplicate.files[base]
        self.assertEqual(duplicate.head_path, new_head)
        self.assertIn(duplicate.new_id, new_base.name)
        self.assertNotIn(PINNED_THREAD_ID, new_head.name)
        self.assertNotIn(REVERTED_ROLLOUT_ID, new_head.name)
        for source_file, new_file in duplicate.files.items():
            content = new_file.read_text()
            self.assertNotIn(PINNED_THREAD_ID, content)
            self.assertNotIn(REVERTED_ROLLOUT_ID, content)
            self.assertEqual(len(content), len(source_file.read_text()))  # byte offsets stay valid
        base_reference = json.loads(new_head.read_text().splitlines()[0])["payload"]["history_base"]
        self.assertEqual(base_reference["thread_id"], duplicate.new_id)
        self.assertEqual(
            self.context.handled_paths, {path.relative_to(self.source_home) for path in (base, head)}
        )

    def test_thread_asset_directories_follow_the_duplicate_id(self):
        self.context.duplicates[PINNED_THREAD_ID] = Duplicate(ORIGINAL_THREAD_ID, Path("head"), {}, {}, "")

        renamed = rename_duplicated_thread_directories(self.context, Path("visualizations/2026/12/04") / PINNED_THREAD_ID / "chart.html")
        rollout = Path("sessions") / f"{PINNED_THREAD_ID}.jsonl"

        self.assertEqual(renamed, Path("visualizations/2026/12/04") / ORIGINAL_THREAD_ID / "chart.html")
        self.assertEqual(rename_duplicated_thread_directories(self.context, rollout), rollout)

    def test_new_uuid7_is_a_time_ordered_version_7_uuid(self):
        first, second = new_uuid7(), new_uuid7()

        for value in (first, second):
            self.assertRegex(value, r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
        self.assertNotEqual(first, second)
        self.assertLessEqual(first[:13], second[:13])


class SourcePinTests(unittest.TestCase):
    PINNED_SECTION_ID = "section-pinned"

    def setUp(self):
        temporary_directory = tempfile.TemporaryDirectory(prefix=".tmp_transfer-tests-")
        self.addCleanup(temporary_directory.cleanup)
        root = Path(temporary_directory.name)
        self.source_home = root / "source"
        self.target_home = root / "target"
        for home in (self.source_home, self.target_home):
            home.mkdir()
            with sqlite3.connect(home / "state_5.sqlite") as connection:
                connection.executescript(
                    "CREATE TABLE thread_sections (id TEXT PRIMARY KEY, name TEXT NOT NULL);"
                    "CREATE TABLE threads (id TEXT PRIMARY KEY, is_pinned INTEGER NOT NULL DEFAULT 0, "
                    "thread_section_id TEXT, section_position INTEGER, section_entered_at_ms INTEGER);"
                    f"INSERT INTO thread_sections VALUES ('{self.PINNED_SECTION_ID}', 'Pinned');"
                )
            with sqlite3.connect(home / ".codex-global-state.sqlite") as connection:
                connection.execute("CREATE TABLE settings (scope TEXT, key TEXT, value TEXT, PRIMARY KEY (scope, key))")
        self.backup_directory = root / "backup"
        self.backup_directory.mkdir()

    def add_thread(self, home, thread_id, *, pinned):
        with sqlite3.connect(home / "state_5.sqlite") as connection:
            connection.execute(
                "INSERT INTO threads VALUES (?, 0, ?, ?, ?)",
                (thread_id, self.PINNED_SECTION_ID, 1000000, 1) if pinned else (thread_id, None, None, None),
            )

    def set_setting(self, home, scope, key, value):
        with sqlite3.connect(home / ".codex-global-state.sqlite") as connection:
            connection.execute("INSERT INTO settings VALUES (?, ?, ?)", (scope, key, json.dumps(value)))

    def context(self, apply):
        context = TransferContext(self.source_home, self.target_home, apply=apply)
        context.backup_directory = self.backup_directory
        return context

    def test_pin_moves_from_source_to_target_and_restore_brings_it_back(self):
        self.add_thread(self.source_home, PINNED_THREAD_ID, pinned=True)
        self.add_thread(self.source_home, UNRELATED_THREAD_ID, pinned=True)
        self.add_thread(self.target_home, PINNED_THREAD_ID, pinned=True)
        owner_scope = "electron-owner-atoms:owner"
        self.set_setting(self.source_home, "global", "pinned-thread-ids", [PINNED_THREAD_ID, UNRELATED_THREAD_ID])
        self.set_setting(self.source_home, owner_scope, "app-server-pinned-thread-order-v1", [PINNED_THREAD_ID])
        self.set_setting(
            self.source_home, owner_scope, "unified-sidebar-pinned-order-v1", [f"codex:thread:local:{PINNED_THREAD_ID}"]
        )
        pinned_ids = {PINNED_THREAD_ID, UNRELATED_THREAD_ID}
        context = self.context(apply=True)
        # The unrelated thread was not transferred, so it keeps its pin in the source.
        moved = pins_moved_to_target(context, pinned_ids, {PINNED_THREAD_ID}, set(), set())
        self.assertEqual(moved, {PINNED_THREAD_ID})

        unpin_in_source(context, moved)

        self.assertEqual(read_home_pinned_thread_ids(self.source_home), {UNRELATED_THREAD_ID})
        with sqlite3.connect(self.source_home / ".codex-global-state.sqlite") as connection:
            settings = {key: json.loads(value) for key, value in connection.execute("SELECT key, value FROM settings")}
        self.assertEqual(
            settings,
            {
                "pinned-thread-ids": [UNRELATED_THREAD_ID],
                "app-server-pinned-thread-order-v1": [],
                "unified-sidebar-pinned-order-v1": [],
            },
        )
        self.assertEqual(read_home_pinned_thread_ids(self.target_home), {PINNED_THREAD_ID})

        (self.backup_directory / "manifest.json").write_text(
            json.dumps(
                {
                    "source_home": str(self.source_home),
                    "target_home": str(self.target_home),
                    "backed_up_files": [],
                    "absent_files": [],
                    "created_files": [],
                    "created_directories": [],
                    "source_backed_up_files": context.source_backed_up_files,
                }
            )
        )
        with unittest.mock.patch("transfer_codex_sessions.ensure_app_closed"):
            restore(self.backup_directory, self.target_home)
        self.assertEqual(read_home_pinned_thread_ids(self.source_home), pinned_ids)

    def test_dry_run_predicts_pins_without_touching_the_source(self):
        self.add_thread(self.source_home, PINNED_THREAD_ID, pinned=True)
        self.add_thread(self.source_home, ORIGINAL_THREAD_ID, pinned=True)
        self.add_thread(self.target_home, ORIGINAL_THREAD_ID, pinned=False)
        context = self.context(apply=False)
        # A new thread brings its pin along; one already in the target unpinned there stays pinned in the source.
        moved = pins_moved_to_target(
            context, {PINNED_THREAD_ID, ORIGINAL_THREAD_ID}, {PINNED_THREAD_ID}, {ORIGINAL_THREAD_ID}, set()
        )
        self.assertEqual(moved, {PINNED_THREAD_ID})
        unpin_in_source(context, moved)
        self.assertEqual(read_home_pinned_thread_ids(self.source_home), {PINNED_THREAD_ID, ORIGINAL_THREAD_ID})
        self.assertFalse(context.source_backed_up_files)


if __name__ == "__main__":
    unittest.main()

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from transfer_codex_sessions import (
    Selection,
    TransferContext,
    TransferError,
    collect_rollout_lineage,
    compare_rollouts,
    merge_directory_tree,
    replace_rollouts,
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


if __name__ == "__main__":
    unittest.main()

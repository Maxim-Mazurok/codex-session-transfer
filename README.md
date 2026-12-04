# codex-session-transfer

Move every thread from one ChatGPT/Codex desktop `CODEX_HOME` to another, while each home keeps its own login.

This is useful when you run several instances of the ChatGPT desktop app side by side with different accounts:

```sh
open -n --env "CODEX_HOME=$HOME/.chatgpt-2" -a ChatGPT
open -n --env "CODEX_HOME=$HOME/.chatgpt-3" -a ChatGPT
```

The script copies threads from `~/.chatgpt-2` into `~/.chatgpt-3`. That includes completed, failed, interrupted and archived threads. Neither login is touched.

> Not affiliated with OpenAI. It reads and writes the app's private on-disk state, which can change in any app update. It always takes a backup first.

## Requirements

- macOS with the ChatGPT desktop app (Codex)
- Python 3.11+ (standard library only). `--pinned-only` with compressed rollouts needs Python 3.14+ or the `zstd` command
- Both homes must have been opened at least once while signed in, with the same app version
- **Quit every ChatGPT app instance** before `--apply` or `--restore`. The script refuses to write while the app is running.

Tested with ChatGPT desktop `26.1120.50957` and its bundled `codex-cli 0.171.0-alpha.13.2`.

## Usage

```sh
# 1. Dry run (default): lists the threads and every change it would make
python3 transfer_codex_sessions.py --source ~/.chatgpt-2 --target ~/.chatgpt-3

# 2. Apply: backs up the target, merges, then verifies
python3 transfer_codex_sessions.py --source ~/.chatgpt-2 --target ~/.chatgpt-3 --apply

# 3. Undo, if needed, using the backup directory printed by step 2
python3 transfer_codex_sessions.py --target ~/.chatgpt-3 --restore ~/.chatgpt-3.transfer-backup-<timestamp>
```

### Pinned threads only

```sh
python3 transfer_codex_sessions.py --source ~/.codex --target ~/.chatgpt-2 --pinned-only          # dry run
python3 transfer_codex_sessions.py --source ~/.codex --target ~/.chatgpt-2 --pinned-only --apply
```

`--pinned-only` copies the pinned threads and the subagent threads they spawned, plus only their files, projects and settings. This includes earlier rollout files referenced by paginated history, such as history before a revert or fork, without importing extra thread rows. Global prompt history and ambient suggestions are left out.

The source home is only read, never modified. You can run the script again safely. A thread that is already in the target is compared with the source's copy:

| Target's history vs source's | What happens |
| --- | --- |
| Identical | Nothing. |
| Target's rollout is a byte-for-byte prefix of the source's (the thread was continued in the source) | **Updated**: the target rollout is replaced by the source's, and the thread's rows in `state_5.sqlite`, `thread_history_1.sqlite` and the sidebar catalog are overwritten to match. The target keeps its own pin, section and project placement. The replaced rollout is saved in the backup and `--restore` puts it back. |
| Source's is a prefix of the target's (the target is newer) | Left as is. |
| Neither extends the other (the thread was continued in both homes) | Left as is, with a warning. Duplicating such a thread under a new ID is not supported. |

A pinned-only rerun also restores any missing referenced rollout files available in the source.

## What gets transferred

| What                                                                                          | How                                                                                                                                         |
| --------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| Rollout files (`sessions/`, `archived_sessions/`)                                             | Copied byte for byte, whether plain `.jsonl` or compressed `.jsonl.zst`. A target file that already exists is kept, except the rollout of a thread that is updated (see above). A thread whose rollout no longer exists is skipped with a warning.                                                                            |
| Thread assets (`visualizations/`, `ambient-suggestions/`, `attachments/`, `generated_images/`) | Copied. A target file that already exists is kept.                                                                                          |
| `state_5.sqlite`                                                                              | Thread rows are inserted with `rollout_path` rewritten to the target home. Rows of updated threads are overwritten. Sections, read receipts, attachments, tools and spawn edges are also copied. Projects are matched by their root paths, or created. |
| `thread_history_1.sqlite`, `goals_1.sqlite`, `queue_1.sqlite`, `memories_1.sqlite`             | Rows for the transferred threads are copied. For updated threads `thread_history_1.sqlite` rows are replaced, the others only get missing rows. A database that is missing from the target is created.                                         |
| `sqlite/codex.db` (sidebar catalog)                                                           | Catalog rows for the transferred threads are copied, so the sidebar shows them right away, including threads with an empty preview.          |
| `.codex-global-state.sqlite` (UI settings)                                                    | Only thread-related settings are merged: titles, project membership, drafts, prompt history, project order and appearance. Per-account keys are mapped to the target account. |
| `config.toml`                                                                                 | `[projects."<path>"]` trust entries are added for the transferred threads' folders, if the target does not have them yet.                   |
| `session_index.jsonl`                                                                         | Lines for the transferred threads are appended. An updated thread's lines are replaced.                                                                                             |

### Never transferred

- `auth.json`, `installation_id` and any other login or credential files
- Account-scoped settings, other than the thread-related keys listed above
- Anything not related to threads

## Safety

- **Dry run by default.** Database merges run inside a transaction that is rolled back, so the dry run tests the real inserts.
- **Backup before writing.** The target's databases, `config.toml` and `session_index.jsonl` are copied to `<target>.transfer-backup-<timestamp>/`. A `manifest.json` lists every file and directory the transfer created, so `--restore` can remove them.
- **Pre-flight checks**:
  - both homes are initialised and signed in
  - the target has every schema migration the source has
  - target tables contain every source column
  - no rollout file in the target conflicts with one being copied
  - a pinned-only transfer can locate all referenced history rollouts in either home
  - foreign keys stay valid
- **Post-transfer verification**:
  - every thread exists in the target and points to a rollout file inside the target home
  - each rollout starts with that thread's metadata
  - all referenced rollouts for the pinned-only selection can be located in the target
  - `PRAGMA integrity_check` passes for every database

## Caveats

- Rollout files are copied unchanged. Text inside a rollout that mentions the source home path still mentions it. This is historical content and is not used to locate the thread.
- Unread markers are not carried over.
- If the target's sidebar catalog has never been built, the script warns about it. In that case the app rebuilds the catalog on its first launch, and that rebuild skips threads with an empty preview, such as a thread interrupted before its first message. Open the target home once before transferring to avoid this.
- Both accounts used during testing were in the same ChatGPT workspace. Transferred threads were checked with the app's own `codex app-server`, using `thread/list` and `thread/read`. Continuing a transferred thread under a different account was not tested.

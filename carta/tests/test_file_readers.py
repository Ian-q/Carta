"""Every place in the package that opens, reads or lists files is accounted for here.

A new one fails ``test_every_reader_is_listed`` until it is added to the group that says
why it is safe. A file that a repository can choose (by a setting, a symlink, a sidecar
or the index) must be checked first with ``carta/embed/containment.py``; what those checks
do is tested in ``carta/embed/tests/test_containment.py`` and ``test_write_containment.py``.

The search is by the name of the called function, so it does not see a reader called
through a variable, and it cannot tell whether a listed function still does its check.
"""
import ast
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1]

# Standard library and third-party calls that read, copy or list files.
READERS = {"open", "read_text", "read_bytes", "glob", "rglob", "iterdir", "walk", "scandir",
           "listdir", "load_workbook", "copy2", "copyfile", "copytree", "copyfileobj", "move"}
# Carta's own functions that read the document they are given: their callers count too.
DOCUMENT_READERS = {
    "parse_frontmatter", "compute_file_hash", "is_lfs_pointer", "_pdf_page_count",
    "extract_markdown_text", "extract_pdf_text", "extract_pdf_text_and_classify",
    "extract_image_descriptions", "extract_image_descriptions_intelligent", "extract_pdf",
    "embed_pdf_pages", "render_page_png", "_csv_sheets", "_xlsx_sheets",
    "generate_sidecar_stub", "run_embed_file"}
SUBPROCESS = {"run", "Popen", "check_output", "check_call"}


def _calls():
    for path in sorted(PACKAGE.rglob("*.py")):
        if "tests" in path.relative_to(PACKAGE).parts:
            continue
        module = path.relative_to(PACKAGE).as_posix()
        todo = [(ast.parse(path.read_text(encoding="utf-8")), "")]
        while todo:
            node, where = todo.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                where = f"{where}.{node.name}".lstrip(".")
            if isinstance(node, ast.Call):
                f = node.func
                name = getattr(f, "id", None) or getattr(f, "attr", None)
                owner = ast.unparse(f.value) if isinstance(f, ast.Attribute) else ""
                if (name in READERS | DOCUMENT_READERS
                        or name in SUBPROCESS and "subprocess" in owner):
                    yield f"{module}:{where}:{name}"
            todo.extend((child, where) for child in ast.iter_child_nodes(node))


# The path is checked in this function, or by the function that supplies it.
CHECKED = """
audit/audit.py:detect_hash_mismatches:compute_file_hash
audit/audit.py:detect_stale_sidecars:compute_file_hash
cli.py:cmd_embed:run_embed_file
embed/containment.py:read_page_png:open
embed/enrichment.py:record_enrichment:compute_file_hash
embed/file_embed.py:_embed_visual_pages_colpali:embed_pdf_pages
embed/file_embed.py:_extract_pages:extract_markdown_text
embed/file_embed.py:_extract_pages:extract_pdf_text
embed/file_embed.py:_extract_pages:extract_pdf_text_and_classify
embed/file_embed.py:_inline_image_descriptions:extract_image_descriptions
embed/file_embed.py:_inline_image_descriptions:extract_image_descriptions_intelligent
embed/flags.py:flag_file:_pdf_page_count
embed/flags.py:flag_file:generate_sidecar_stub
embed/induct.py:resolve_doc_type:parse_frontmatter
embed/integrity.py:scan_corpus_integrity:compute_file_hash
embed/orchestrator.py:run_embed:compute_file_hash
embed/orchestrator.py:run_embed:generate_sidecar_stub
embed/orchestrator.py:run_embed:is_lfs_pointer
embed/orchestrator.py:run_embed_file:compute_file_hash
embed/orchestrator.py:run_embed_file:generate_sidecar_stub
embed/repair.py:_pages_to_requeue:_pdf_page_count
embed/repair.py:run_repair:run_embed_file
embed/sidecar_updates.py:_backfill_file_hashes:compute_file_hash
embed/sidecar_updates.py:migrate_sidecars:move
embed/sidecar_walk.py:quarantine_sidecars:move
embed/staleness.py:classify:compute_file_hash
embed/status.py:StatusWriter._write:open
embed/visual_drain.py:_colpali_one_page:embed_pdf_pages
embed/visual_drain.py:_extract_page:open
embed/visual_drain.py:_plan_pages:open
hook/claude_md.py:_read_sections:read_text
hook/health.py:check_wrapper._refresh:copy2
install/bootstrap.py:_register_hooks:copy2
mcp/server.py:_carta_embed_scoped:run_embed_file
memory/capture.py:capture_note:run_embed_file
scanner/scanner.py:_query_related:read_text
scanner/scanner.py:check_embed_lfs_not_pulled:read_bytes
scanner/scanner.py:run_scan:parse_frontmatter
search/focus.py:_attach_page_images:render_page_png
search/focus.py:render_page_png:open
search/graph.py:build_doc_index:parse_frontmatter
search/graph.py:build_related_graph:parse_frontmatter
share.py:_copy_sidecars_non_destructive:copy2
share.py:_copy_sidecars_non_destructive:rglob
share.py:_copy_state_tree:copytree
share.py:_import_rel:read_text
share.py:_read_bundled_config:read_text
share.py:_read_manifest:read_text
share.py:_unpack_bundle:copyfileobj
share.py:run_export:copy2
share.py:_unpack_bundle:open
share.py:_unsafe_sidecar:read_text
vision/router.py:load_vision_checkpoint:read_text
"""

# Reads the file it is given. Its callers are in this list, by DOCUMENT_READERS.
HELPERS = """
embed/colpali.py:ColPaliEmbedder.embed_pdf_pages:open
embed/discovery.py:is_lfs_pointer:read_bytes
embed/flags.py:_pdf_page_count:open
embed/lifecycle.py:compute_file_hash:read_bytes
embed/parse.py:extract_markdown_text:read_text
embed/parse.py:extract_pdf_text:open
embed/parse.py:extract_pdf_text_and_classify:open
embed/tabular.py:_csv_sheets:open
embed/tabular.py:_xlsx_sheets:load_workbook
embed/tabular.py:extract_spreadsheet_text:_csv_sheets
embed/tabular.py:extract_spreadsheet_text:_xlsx_sheets
embed/vision.py:extract_image_descriptions:open
scanner/scanner.py:parse_frontmatter:read_text
vision/router.py:SmartRouter.extract_pdf:open
vision/router.py:extract_image_descriptions_intelligent:extract_pdf
"""

# Lists names only. What is read afterwards is checked file by file.
LISTS = """
embed/containment.py:SourceGuard._on_disk:listdir
embed/discovery.py:_iter_inductable_files:walk
embed/induct.py:legacy_candidates:iterdir
embed/sidecar_updates.py:migrate_sidecars:walk
embed/sidecar_walk.py:_walk:walk
graph/build.py:_walk_paths:walk
graph/scan.py:_present:walk
install/bootstrap.py:_install_skills:iterdir
install/bootstrap.py:_packaged_skills:iterdir
install/bootstrap.py:_register_hooks:glob
install/preflight.py:PreflightChecker._expected_skill_names:iterdir
scanner/scanner.py:_iter_md_files:rglob
scanner/scanner.py:check_embed_drift:rglob
scanner/scanner.py:check_embed_induction_needed:rglob
scanner/scanner.py:check_embed_lfs_not_pulled:rglob
scanner/scanner.py:check_embed_transcript_unprocessed:glob
scanner/scanner.py:check_embed_transcript_unprocessed:iterdir
scanner/scanner.py:check_nested_docs_folders:rglob
scanner/scanner.py:check_orphaned_doc:iterdir
scanner/scanner.py:run_scan:rglob
search/graph.py:_iter_md_paths:glob
search/graph.py:_iter_md_paths:rglob
share.py:run_export:iterdir
status.py:scan_for_projects:walk
"""

# The graph arm: opens without following links, or reads git objects.
NO_LINKS = """
graph/eval/holdout.py:load_external_graph:open
graph/eval/replay.py:MentionProvider._load:read_text
graph/eval/symbol_replay.py:SymbolSource._index:open
graph/eval/symbol_replay.py:SymbolSource._index:read_text
graph/eval/symbol_replay.py:SymbolSource.table_at:read_text
graph/gitio.py:BlobReader.__init__:Popen
graph/gitio.py:_diff_tree_events:Popen
graph/gitio.py:_run:run
graph/safeio.py:_open:open
graph/safeio.py:create_exclusive:open
graph/safeio.py:write_text_replacing:open
graph/symbols.py:run_ctags:Popen
"""

# Carta's own files under .carta/, parsed as YAML, JSON or a number. A link is followed,
# but only known fields are used.
STATE = """
audit/audit.py:detect_missing_source_sidecars:read_text
config.py:load_config:open
embed/containment.py:project_config:read_text
embed/schedule.py:index_age:read_text
embed/schedule.py:newest_indexed_at:read_text
embed/induct.py:read_sidecar:open
embed/lock.py:_read_pid:read_text
embed/lock.py:acquire:open
embed/sidecar_io.py:load_sidecar_for_update:open
hook/claude_md_sidecar.py:latest_embed_time:read_text
hook/claude_md_sidecar.py:load_sync_sidecar:read_text
hook/health.py:check_wrapper:read_text
install/bootstrap.py:_write_config:read_text
scanner/scanner.py:_load_previous_scan:read_text
scanner/scanner.py:parse_sidecar:read_text
share.py:run_import:read_text
status.py:_lock_alive:read_text
status.py:_read_json:read_text
status.py:read_project_config:read_text
statusline.py:read_status:read_text
update/checker.py:_read_cache:read_text
"""

# Named by the person running the command, or kept in their home or temporary folder.
USER = """
embed/perf.py:_write_perf_log_entry:open
auth.py:_read_file:open
embed/schedule.py:last_run:read_text
eval/compare.py:load_baseline:read_text
hook/down_cache.py:_load:read_text
eval/harness.py:load_asked_on:read_text
eval/harness.py:load_eval_set:read_text
eval/harness.py:load_eval_target:read_text
eval/recall.py:load_recall_queries:read_text
graph/symbols.py:run_ctags:open
hook/eval/calibrate.py:_load:open
hook/eval/calibrate.py:_load_queries:read_text
hook/eval/calibrate.py:dump_chunks:open
hook/eval/eval_supersession.py:main:read_text
install/plugin.py:_read_json:read_text
registry.py:_read:read_text
registry.py:locked:open
registry.py:mark_seen:open
search/trace.py:append_trace:open
sessions/consent.py:load_approvals:read_text
share.py:_upload_snapshot:open
share.py:run_export:open
statusline.py:find_statusline_script:read_text
statusline.py:install_into_script:read_text
statusline.py:uninstall_from_script:read_text
trust.py:_read_json:read_text
trust.py:notice_once:iterdir
trust.py:notice_once:open
"""

# Runs git, docker, ctags or an installer with fixed arguments.
COMMANDS = """
cli.py:_doctor_quarantine_ignored:run
cli.py:cmd_hook:run
embed/orphans.py:_git:run
graph/symbols.py:_probe:Popen
hook/health.py:_python3_has_yaml:run
hook/stale_scan.py:_git:run
install/auto_fix.py:AutoInstaller._container_exit_code:run
install/auto_fix.py:AutoInstaller._is_docker_running:run
install/auto_fix.py:AutoInstaller._qdrant_container_exists:run
install/auto_fix.py:AutoInstaller._start_existing_qdrant:run
install/auto_fix.py:AutoInstaller._start_qdrant_container:run
install/bootstrap.py:_directory_name:run
install/preflight.py:PreflightChecker._check_docker_installed:run
install/preflight.py:PreflightChecker._check_docker_running:run
install/preflight.py:PreflightChecker._check_ollama_model:run
install/preflight.py:PreflightChecker._check_pip:run
scanner/scanner.py:get_changed_since_hash:run
sessions/project.py:main_checkout:run
sessions/project.py:git_worktrees:run
scanner/scanner.py:get_current_git_hash:run
scanner/scanner.py:get_file_last_commit_date:run
scanner/scanner.py:run_scan:run
status.py:worktree_layout:run
update/updater.py:_detect_install_method:run
update/updater.py:run_update:run
"""

# carta init and the git hook: fixed files, compared or added to, not sent anywhere.
INSTALL = """
hook/git_hook.py:install_hook:read_text
hook/git_hook.py:uninstall_hook:read_text
hook/health.py:git_hook_installed:read_text
install/auto_fix.py:AutoInstaller._detect_linux_distro:open
install/bootstrap.py:_append_claude_md:open
install/bootstrap.py:_append_claude_md:read_text
install/bootstrap.py:_install_skills:copytree
install/bootstrap.py:_is_carta_source_checkout:read_text
install/bootstrap.py:_same_text:read_bytes
install/bootstrap.py:_update_gitignore:open
install/bootstrap.py:_update_gitignore:read_text
"""

# KNOWN LIMIT: folders the sessions.* settings may move. Not checked here; reading them is
# a matter of trusting the repository (#223).
SESSIONS = """
sessions/claude_mem.py:transcript_ids:scandir
sessions/hooks.py:_touch:iterdir
sessions/project.py:candidate_transcripts:glob
sessions/project.py:candidate_transcripts:iterdir
sessions/hooks.py:_run_locked:open
sessions/hooks.py:spawn_detached:Popen
sessions/hooks.py:spawn_detached:open
sessions/hooks.py:stale_transcripts:read_text
sessions/index.py:_sha256:open
sessions/index.py:load_state:read_text
sessions/transcript.py:iter_lines:open
"""

# A .git file and the worktree records it names: at most 4 KB of a regular file, compared
# to decide which project a folder is, never shown or sent.
GIT_FILES = """
trust.py:_read_line:open
"""

GROUPS = [CHECKED, HELPERS, LISTS, NO_LINKS, STATE, USER, COMMANDS, INSTALL, SESSIONS,
          GIT_FILES]


def test_every_reader_is_listed():
    listed = [key for group in GROUPS for key in group.split()]
    assert len(listed) == len(set(listed)), "a reader is in two groups"
    found = set(_calls())
    assert not found - set(listed), (
        "New file readers. If the repository can choose the path, check it with "
        "carta/embed/containment.py first; then add each to the group that fits: "
        f"{sorted(found - set(listed))}")
    assert not set(listed) - found, f"No longer in the package: {sorted(set(listed) - found)}"


def test_the_search_sees_wrapped_and_aliased_owners():
    found = set(_calls())
    assert "scanner/scanner.py:run_scan:parse_frontmatter" in found
    assert "search/focus.py:render_page_png:open" in found
    assert "cli.py:cmd_hook:run" in found

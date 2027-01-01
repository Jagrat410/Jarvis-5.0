"""Isolated code inspection, transactional editing, and verification tools."""

from code_engineer.architect import architect_feature
from code_engineer.ast_indexer import index_symbols
from code_engineer.patcher import (
    PatchError,
    apply_patch,
    apply_verified_changes,
    engineer_file,
)
from code_engineer.snapshots import create_snapshot, rollback_snapshot
from code_engineer.verifier import run_checks, run_python_file, verify_staged_changes

__all__ = [
    "PatchError",
    "apply_patch",
    "apply_verified_changes",
    "architect_feature",
    "create_snapshot",
    "engineer_file",
    "index_symbols",
    "rollback_snapshot",
    "run_checks",
    "run_python_file",
    "verify_staged_changes",
]

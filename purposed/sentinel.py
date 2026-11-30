import os
import sys
import ast
import re
import json
import zipfile
import argparse
from datetime import datetime

# ==============================================================================
# CONFIGURATION & SAFETY LIMITS
# ==============================================================================
MAX_SNAPSHOTS = 5                 # Keeps only the 5 most recent backups
MAX_BACKUP_FILES = 500            # Hard stop if folder has > 500 files
MAX_BACKUP_MB = 100               # Hard stop if folder exceeds 100 MB

# Only inspect lightweight text/code files; completely ignores heavy binaries
ALLOWED_TEXT_EXTENSIONS = (".py", ".json", ".yaml", ".yml", ".txt", ".md", ".bat", ".ps1")

# Directories to always skip during scans and backups
DEFAULT_IGNORE_DIRS = {".git", "__pycache__", "venv", ".venv", "_snapshots", "node_modules"}

# Folders that Sentinel is strictly forbidden from scanning or zipping
FORBIDDEN_NAMES = {"windows", "program files", "program files (x86)", "programdata", "users", "system32"}

# Regex patterns to catch accidental hardcoded secrets before pushing to GitHub
SECRET_PATTERNS = {
    "Discord Webhook": r"https://discord(?:app)?\.com/api/webhooks/\d+/[\w-]+",
    "Google / Gemini API Key": r"AIza[0-9A-Za-z-_]{35}",
    "Generic Secret Assignment": r"(?i)(api_key|secret|token|password)\s*=\s*['\"][A-Za-z0-9_\-]{16,}['\"]"
}

# ==============================================================================
# GUARDRAIL 1: TARGET SAFETY VALIDATION
# ==============================================================================
def is_safe_target(target_dir):
    r"""Blocks root drives (C:\, D:\) and protected OS/Program directories."""
    abs_path = os.path.abspath(target_dir)

    if not os.path.exists(abs_path) or not os.path.isdir(abs_path):
        print(f"[SENTINEL BLOCK] Target directory does not exist: {abs_path}")
        return False

    # Block drive roots (e.g., C:\ or /)
    drive, tail = os.path.splitdrive(abs_path)
    if tail in ("\\", "/", ""):
        print(f"[SENTINEL BLOCK] Refusing to scan root drive: {abs_path}")
        return False

    # Block top-level OS or Steam/Program folders (e.g., C:\Windows, C:\Program Files)
    parts = [p.lower() for p in abs_path.split(os.sep) if p]
    if len(parts) <= 2 and any(p in FORBIDDEN_NAMES for p in parts):
        print(f"[SENTINEL BLOCK] Refusing to scan protected system path: {abs_path}")
        return False

    return True

# ==============================================================================
# 1. SYNTAX & CONFIG VALIDATION (.py and .json)
# ==============================================================================
def check_syntax(target_dir):
    """Scans all .py and .json files for syntax errors before runtime."""
    errors = []
    files_checked = 0

    for root, dirs, files in os.walk(target_dir):
        dirs[:] = [d for d in dirs if d not in DEFAULT_IGNORE_DIRS]

        for file in files:
            full_path = os.path.join(root, file)
            rel_path = os.path.relpath(full_path, target_dir)

            # Check Python files using built-in Abstract Syntax Tree (ast)
            if file.endswith(".py"):
                files_checked += 1
                try:
                    with open(full_path, "r", encoding="utf-8") as f:
                        source = f.read()
                    ast.parse(source, filename=rel_path)
                except SyntaxError as e:
                    errors.append(f"[PY SYNTAX] {rel_path} (Line {e.lineno}): {e.msg}")
                except Exception as e:
                    errors.append(f"[PY READ ERROR] {rel_path}: {e}")

            # Check JSON files (blueprints, modinfo.json, configs)
            elif file.endswith(".json"):
                files_checked += 1
                try:
                    with open(full_path, "r", encoding="utf-8") as f:
                        json.load(f)
                except json.JSONDecodeError as e:
                    errors.append(f"[JSON SYNTAX] {rel_path} (Line {e.lineno}, Col {e.colno}): {e.msg}")
                except Exception as e:
                    errors.append(f"[JSON READ ERROR] {rel_path}: {e}")

    return files_checked, errors

# ==============================================================================
# 2. CREDENTIAL & SECRET GUARD (GitHub Safety)
# ==============================================================================
def scan_for_secrets(target_dir):
    """Warns if API keys or Discord webhooks are hardcoded outside .env files."""
    warnings = []

    for root, dirs, files in os.walk(target_dir):
        dirs[:] = [d for d in dirs if d not in DEFAULT_IGNORE_DIRS]

        for file in files:
            # Guardrail: Skip .env files and only read whitelisted text extensions
            if file == ".env" or not file.endswith(ALLOWED_TEXT_EXTENSIONS):
                continue

            full_path = os.path.join(root, file)
            rel_path = os.path.relpath(full_path, target_dir)

            try:
                with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                    for line_num, line in enumerate(f, start=1):
                        for label, pattern in SECRET_PATTERNS.items():
                            if re.search(pattern, line):
                                warnings.append(f"[SECRET ALERT] {label} detected in {rel_path} (Line {line_num})")
            except Exception:
                continue

    return warnings


# ==============================================================================
# 3. GUARDED ROLLING ZIP SNAPSHOTS (Instant Pre-Test Rollback)
# ==============================================================================
def create_snapshot(target_dir):
    """Creates a timestamped zip backup after verifying file count and size caps."""
    files_to_zip = []
    total_bytes = 0

    for root, dirs, files in os.walk(target_dir):
        dirs[:] = [d for d in dirs if d not in DEFAULT_IGNORE_DIRS]
        for file in files:
            full_path = os.path.join(root, file)
            arcname = os.path.relpath(full_path, target_dir)
            files_to_zip.append((full_path, arcname))
            total_bytes += os.path.getsize(full_path)

            # Guardrail 2: Abort backup if folder is too large (prevents game-folder zip bombs)
            if len(files_to_zip) > MAX_BACKUP_FILES:
                return None, f"SKIPPED (Exceeds {MAX_BACKUP_FILES} file safety limit)"
            if total_bytes > (MAX_BACKUP_MB * 1024 * 1024):
                return None, f"SKIPPED (Exceeds {MAX_BACKUP_MB} MB safety limit)"

    snapshot_dir = os.path.join(target_dir, "_snapshots")
    os.makedirs(snapshot_dir, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    folder_name = os.path.basename(os.path.abspath(target_dir))
    zip_name = f"{folder_name}_backup_{timestamp}.zip"
    zip_path = os.path.join(snapshot_dir, zip_name)

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for full_path, arcname in files_to_zip:
            zf.write(full_path, arcname)

    # Prune oldest backups so _snapshots/ never bloats
    existing = sorted(
        [os.path.join(snapshot_dir, f) for f in os.listdir(snapshot_dir) if f.endswith(".zip")],
        key=os.path.getmtime
    )
    while len(existing) > MAX_SNAPSHOTS:
        oldest = existing.pop(0)
        os.remove(oldest)

    return zip_name, "CREATED"

# ==============================================================================
# MASTER PRE-FLIGHT RUNNER & CLI ENTRYPOINT
# ==============================================================================
def run_preflight(target_dir, take_backup=True):
    """Runs all Sentinel checks on a validated target directory."""
    if not is_safe_target(target_dir):
        return False

    abs_target = os.path.abspath(target_dir)
    print(f"\n[SENTINEL] Initiating pre-flight scan on: {abs_target}")
    print("=" * 60)

    # Step 1: Syntax Check
    count, syntax_errors = check_syntax(abs_target)
    print(f"[1/3] Syntax Scan ({count} files checked): ", end="")
    if syntax_errors:
        print(f"FAILED ({len(syntax_errors)} issue(s))")
        for err in syntax_errors:
            print(f"   -> {err}")
    else:
        print("PASSED")

    # Step 2: Secret Scan
    secret_warnings = scan_for_secrets(abs_target)
    print(f"[2/3] Security Scan: ", end="")
    if secret_warnings:
        print(f"WARNING ({len(secret_warnings)} potential leak(s))")
        for warn in secret_warnings:
            print(f"   -> {warn}")
    else:
        print("CLEAN")

    # Step 3: Snapshot Backup (only runs if syntax passed and --no-backup wasn't set)
    if take_backup:
        if not syntax_errors:
            snap_name, status = create_snapshot(abs_target)
            if snap_name:
                print(f"[3/3] Snapshot Backup: {status} ({snap_name})")
            else:
                print(f"[3/3] Snapshot Backup: {status}")
        else:
            print("[3/3] Snapshot Backup: SKIPPED (Fix syntax errors before archiving)")
    else:
        print("[3/3] Snapshot Backup: DISABLED (--no-backup flag used)")

    print("=" * 60)
    return len(syntax_errors) == 0

if __name__ == "__main__":
    # Default target: One folder up from purposed/ (your main bot project folder)
    default_project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

    parser = argparse.ArgumentParser(description="Purposed Pre-Flight Validator & Snapshot Guard")
    parser.add_argument(
        "target",
        nargs="?",
        default=default_project_root,
        help="Optional path to a specific project or mod folder (defaults to parent bot folder)"
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Run syntax and secret checks only without creating a zip snapshot"
    )

    args = parser.parse_args()
    success = run_preflight(args.target, take_backup=not args.no_backup)
    sys.exit(0 if success else 1)

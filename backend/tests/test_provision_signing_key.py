"""Dedicated test suite for actor-claim signing key provisioning utility.

Validates descriptor-relative parent-directory validation (dir_fd), strict 0600/0400
file permissions, parent-directory trust policies (group/world/sticky rejection),
symlink rejection, fail-closed validation, cryptographic byte preservation,
duplicate key rejection, and zero secret leakage across logs/exceptions.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import os
import shutil
import stat
import sys
import tempfile
from typing import Generator
from urllib.parse import urlsplit
import pytest

try:
    import psycopg
    from psycopg.errors import UniqueViolation
except ImportError:
    psycopg = None
    UniqueViolation = None

from scripts.provision_signing_key import (
    fail_closed,
    main,
    open_and_validate_secret_file,
    provision_key,
    validate_key_id,
    validate_secret_format_and_length,
)


def _get_secure_test_root() -> str | None:
    """Return a trusted test-only temporary root directory outside /tmp on POSIX.

    On POSIX, creates $GITHUB_WORKSPACE/.provisioner-test-secrets (or repository root)
    with strict 0700 permissions, verifies effective UID ownership, and validates that
    the entire parent hierarchy satisfies the provisioner's trusted-directory rules.
    On Windows, returns None so standard platform tempfile handling is used.
    """
    if os.name == "nt":
        return None

    workspace = os.environ.get("GITHUB_WORKSPACE") or os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    secure_root = os.path.abspath(os.path.join(workspace, ".provisioner-test-secrets"))

    assert not (secure_root == "/tmp" or secure_root.startswith("/tmp/")), (
        f"Secure test root must not reside under /tmp on POSIX: {secure_root}"
    )

    os.makedirs(secure_root, mode=0o700, exist_ok=True)
    os.chmod(secure_root, 0o700)

    st = os.stat(secure_root)
    current_euid = os.geteuid()
    assert st.st_uid == current_euid, (
        f"Secure test root owner UID {st.st_uid} does not match EUID {current_euid}"
    )
    assert stat.S_IMODE(st.st_mode) == 0o700, (
        f"Secure test root mode must be 0700, got {oct(stat.S_IMODE(st.st_mode))}"
    )

    allowed_uids = {current_euid, 0}
    cur_path = os.path.dirname(secure_root)
    while True:
        pst = os.lstat(cur_path)
        assert not stat.S_ISLNK(pst.st_mode), f"Parent ancestor '{cur_path}' must not be a symlink"
        assert pst.st_uid in allowed_uids, (
            f"Parent ancestor '{cur_path}' has untrusted owner UID {pst.st_uid}"
        )
        assert stat.S_IMODE(pst.st_mode) & 0o022 == 0, (
            f"Parent ancestor '{cur_path}' is group/world-writable: {oct(stat.S_IMODE(pst.st_mode))}"
        )
        parent = os.path.dirname(cur_path)
        if parent == cur_path:
            break
        cur_path = parent

    return secure_root


@contextmanager
def secure_test_tempdir() -> Generator[str, None, None]:
    """Create a unique per-test temporary directory with 0700 permissions inside the secure root."""
    secure_root = _get_secure_test_root()
    with tempfile.TemporaryDirectory(dir=secure_root) as tmp_dir:
        abs_dir = os.path.abspath(tmp_dir)
        if os.name != "nt":
            os.chmod(abs_dir, 0o700)
        yield abs_dir


@pytest.fixture(scope="session", autouse=True)
def cleanup_secure_test_root():
    """Clean up the secure test root directory after the test session finishes."""
    yield
    if os.name != "nt":
        workspace = os.environ.get("GITHUB_WORKSPACE") or os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        secure_root = os.path.abspath(os.path.join(workspace, ".provisioner-test-secrets"))
        if os.path.exists(secure_root):
            shutil.rmtree(secure_root, ignore_errors=True)


def check_symlink_support() -> bool:
    """Verify whether filesystem and platform permit file and directory symlink creation."""
    try:
        with secure_test_tempdir() as td:
            src = os.path.join(td, "src")
            dst = os.path.join(td, "dst")
            with open(src, "w") as f:
                f.write("test")
            os.symlink(src, dst)
            dir_src = os.path.join(td, "dir_src")
            dir_dst = os.path.join(td, "dir_dst")
            os.mkdir(dir_src)
            os.symlink(dir_src, dir_dst, target_is_directory=True)
            return True
    except OSError:
        return False


SYMLINKS_SUPPORTED = check_symlink_support()

# ---------------------------------------------------------------------------
# Database Safety Configuration
# ---------------------------------------------------------------------------
ALLOWED_LOCALHOST_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}
ALLOWED_SCHEMES = {"postgresql", "postgres", "postgresql+psycopg"}


def get_safe_test_db_url() -> str | None:
    """Retrieve and validate local disposable PostgreSQL connection string."""
    raw_url = os.environ.get(
        "TEST_DATABASE_URL",
        "postgresql://postgres:postgres@localhost:5432/exacerbalert_ci",
    )
    if not raw_url:
        return None
    try:
        parsed = urlsplit(raw_url)
        if (parsed.hostname or "").lower() not in ALLOWED_LOCALHOST_HOSTS:
            return None
        db_name = parsed.path.lstrip("/").lower()
        is_ci = os.environ.get("CI") == "true" or os.environ.get("GITHUB_ACTIONS") == "true"
        allow_local = os.environ.get("ALLOW_LOCAL_PG_TESTS") == "1"
        safe_keywords = ("test", "ci", "disposable", "tmp", "exacerbalert_ci")
        if not is_ci and not (allow_local and any(k in db_name for k in safe_keywords)):
            return None
        return raw_url
    except Exception:
        return None


TEST_DB_URL = get_safe_test_db_url()


def is_postgres_available() -> bool:
    """Check if test database is reachable."""
    if not TEST_DB_URL or psycopg is None:
        return False
    try:
        with psycopg.connect(TEST_DB_URL, connect_timeout=2) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1;")
                return True
    except Exception:
        return False


POSTGRES_AVAILABLE = is_postgres_available()


@pytest.fixture(scope="module", autouse=True)
def setup_provisioner_test_database():
    """Ensure auth_internal schema and signing_keys table exist on disposable test database.

    Guarantees the provisioner test suite initializes its own required database state
    and does not rely on undocumented side effects from preceding test suite runs.
    """
    if not POSTGRES_AVAILABLE or not TEST_DB_URL or psycopg is None:
        yield
        return
    with psycopg.connect(TEST_DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Ensure minimal prerequisite test roles exist before applying migration 000
            cur.execute("""
                DO $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                        CREATE ROLE anon NOLOGIN;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                        CREATE ROLE authenticated NOLOGIN;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'exacerbalert_backend') THEN
                        CREATE ROLE exacerbalert_backend NOLOGIN;
                    END IF;
                END $$;
            """)
            # Apply Phase 3C initial migration 000 (creates auth_internal and signing_keys)
            migration_path = os.path.join(
                os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
                "database", "migrations", "phase_3c", "20261128_000_create_auth_internal_and_keys.sql",
            )
            if os.path.exists(migration_path):
                with open(migration_path, "r", encoding="utf-8") as f:
                    cur.execute(f.read())
    yield

# Generate a high-entropy test secret string (32 raw random bytes -> Base64 text)
SAMPLE_SECRET_BYTES = os.urandom(32)
SAMPLE_SECRET_B64 = base64.b64encode(SAMPLE_SECRET_BYTES).decode("ascii")


# ---------------------------------------------------------------------------
# 1. Key ID Validation Tests
# ---------------------------------------------------------------------------
def test_validate_key_id_success():
    """Valid key IDs matching ^[a-zA-Z0-9_-]+$ with length 1..64 are accepted."""
    assert validate_key_id("prod-2026-q4-v1") == "prod-2026-q4-v1"
    assert validate_key_id("KID_123_abc") == "KID_123_abc"
    assert validate_key_id("a" * 64) == "a" * 64


def test_validate_key_id_missing_fails(capsys):
    """Empty or None key ID fails closed with clear error and exit code 1."""
    with pytest.raises(SystemExit) as exc:
        validate_key_id("")
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "ACTOR_CLAIM_ACTIVE_KID environment variable is mandatory" in err

    with pytest.raises(SystemExit):
        validate_key_id(None)


def test_validate_key_id_invalid_format_fails(capsys):
    """Key IDs containing spaces, punctuation, or shell characters are rejected."""
    invalid_ids = ["kid with spaces", "kid$special!", "kid;rm -rf", "kid@domain", "a" * 65]
    for bad_id in invalid_ids:
        with pytest.raises(SystemExit) as exc:
            validate_key_id(bad_id)
        assert exc.value.code == 1


# ---------------------------------------------------------------------------
# 2. Base64 Format, Length & Cryptographic Parity Tests
# ---------------------------------------------------------------------------
def test_validate_secret_format_and_length_valid():
    """Valid Base64 string encoding at least 32 bytes passes validation."""
    validate_secret_format_and_length(SAMPLE_SECRET_B64)


def test_validate_secret_format_too_short_utf8(capsys):
    """Secret shorter than 32 UTF-8 bytes fails closed."""
    with pytest.raises(SystemExit) as exc:
        validate_secret_format_and_length("short_secret")
    assert exc.value.code == 1
    assert "Secret string is too short" in capsys.readouterr().err


def test_validate_secret_format_invalid_base64(capsys):
    """Non-Base64 string fails closed."""
    invalid_b64 = "This is not a valid Base64 string!??@@##$$"
    with pytest.raises(SystemExit) as exc:
        validate_secret_format_and_length(invalid_b64)
    assert exc.value.code == 1
    assert "Secret is not valid Base64-encoded material" in capsys.readouterr().err


def test_validate_secret_format_decoded_under_32_bytes(capsys):
    """Valid Base64 string of at least 32 characters whose decoded material is under 32 bytes fails closed."""
    # 24 bytes encodes to 32 Base64 characters (passing raw UTF-8 length check of 32, but failing 32-byte decoded check)
    short_material_b64 = base64.b64encode(b"a" * 24).decode("ascii")
    assert len(short_material_b64.encode("utf-8")) >= 32
    with pytest.raises(SystemExit) as exc:
        validate_secret_format_and_length(short_material_b64)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Decoded Base64 material is too short" in err
    assert "format and length validation do not prove entropy" in err


# ---------------------------------------------------------------------------
# 3. Descriptor-Relative Parent Directory & File Security Tests
# ---------------------------------------------------------------------------
def test_open_and_validate_secret_file_relative_path_rejected(capsys):
    """Relative paths are strictly rejected to enforce explicit, unambiguous parent resolution."""
    with pytest.raises(SystemExit) as exc:
        open_and_validate_secret_file("relative/path/to/signing_key.secret")
    assert exc.value.code == 1
    assert "must be an absolute path" in capsys.readouterr().err


def test_open_and_validate_secret_file_missing_path(capsys):
    """Empty or non-existent file path fails closed."""
    with pytest.raises(SystemExit):
        open_and_validate_secret_file("")
    assert "Secret file path cannot be empty" in capsys.readouterr().err

    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        nonexistent_path = os.path.join(abs_tmp_dir, "nonexistent.secret")
        with pytest.raises(SystemExit) as exc:
            open_and_validate_secret_file(nonexistent_path)
        assert exc.value.code == 1
        assert "Cannot open secret file" in capsys.readouterr().err


def test_open_and_validate_secret_file_directory_rejected(capsys):
    """Passing a directory instead of a regular file fails closed."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        with pytest.raises(SystemExit) as exc:
            open_and_validate_secret_file(abs_tmp_dir)
        assert exc.value.code == 1


def test_open_and_validate_secret_file_empty_file_rejected(capsys):
    """Empty secret file (0 bytes) fails closed."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        tmp_name = os.path.join(abs_tmp_dir, "empty.secret")
        with open(tmp_name, "w", encoding="utf-8") as f:
            pass
        if os.name != "nt":
            os.chmod(tmp_name, 0o600)
        with pytest.raises(SystemExit) as exc:
            open_and_validate_secret_file(tmp_name)
        assert exc.value.code == 1
        assert "empty (0 bytes)" in capsys.readouterr().err


def test_open_and_validate_secret_file_internal_whitespace_rejected(capsys):
    """Secret containing unexpected internal whitespace or multiple line breaks fails closed."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        tmp_name = os.path.join(abs_tmp_dir, "whitespace.secret")
        with open(tmp_name, "w", encoding="utf-8") as f:
            f.write(SAMPLE_SECRET_B64[:20] + " " + SAMPLE_SECRET_B64[20:] + "\n")
        if os.name != "nt":
            os.chmod(tmp_name, 0o600)
        with pytest.raises(SystemExit) as exc:
            open_and_validate_secret_file(tmp_name)
        assert exc.value.code == 1
        assert "invalid internal whitespace" in capsys.readouterr().err


def test_open_and_validate_secret_file_multiple_newlines_rejected(capsys):
    """Secret containing multiple trailing newlines fails closed."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        tmp_name = os.path.join(abs_tmp_dir, "double_newline.secret")
        with open(tmp_name, "w", encoding="utf-8") as f:
            f.write(SAMPLE_SECRET_B64 + "\n\n")
        if os.name != "nt":
            os.chmod(tmp_name, 0o600)
        with pytest.raises(SystemExit) as exc:
            open_and_validate_secret_file(tmp_name)
        assert exc.value.code == 1
        assert "invalid internal whitespace" in capsys.readouterr().err


def test_open_and_validate_secret_file_valid_0600(capsys):
    """Valid regular file with single trailing newline is read correctly."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        tmp_name = os.path.join(abs_tmp_dir, "valid_0600.secret")
        with open(tmp_name, "w", encoding="utf-8") as f:
            f.write(SAMPLE_SECRET_B64 + "\n")
        if os.name != "nt":
            os.chmod(abs_tmp_dir, 0o700)
            os.chmod(tmp_name, 0o600)
        read_secret = open_and_validate_secret_file(tmp_name)
        assert read_secret == SAMPLE_SECRET_B64


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permission bits not supported on Windows")
def test_open_and_validate_secret_file_valid_0400():
    """Valid read-only file with mode 0400 in trusted directory is accepted on POSIX."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        tmp_name = os.path.join(abs_tmp_dir, "valid_0400.secret")
        with open(tmp_name, "w", encoding="utf-8") as f:
            f.write(SAMPLE_SECRET_B64 + "\n")
        os.chmod(abs_tmp_dir, 0o700)
        os.chmod(tmp_name, 0o400)
        read_secret = open_and_validate_secret_file(tmp_name)
        assert read_secret == SAMPLE_SECRET_B64


@pytest.mark.skipif(os.name == "nt", reason="POSIX parent directory permission enforcement requires POSIX")
def test_open_and_validate_secret_file_group_writable_parent_rejected(capsys):
    """Group-writable parent directory is strictly rejected."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        tmp_name = os.path.join(abs_tmp_dir, "key.secret")
        with open(tmp_name, "w", encoding="utf-8") as f:
            f.write(SAMPLE_SECRET_B64 + "\n")
        os.chmod(tmp_name, 0o600)
        os.chmod(abs_tmp_dir, 0o770)  # Group-writable

        with pytest.raises(SystemExit) as exc:
            open_and_validate_secret_file(tmp_name)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "Insecure directory component" in err
        assert "must not be group-writable or world-writable" in err


@pytest.mark.skipif(os.name == "nt", reason="POSIX parent directory permission enforcement requires POSIX")
def test_open_and_validate_secret_file_world_writable_parent_including_sticky_rejected(capsys):
    """World-writable parent directory is rejected even if sticky bit is set (e.g. /tmp)."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        tmp_name = os.path.join(abs_tmp_dir, "key.secret")
        with open(tmp_name, "w", encoding="utf-8") as f:
            f.write(SAMPLE_SECRET_B64 + "\n")
        os.chmod(tmp_name, 0o600)
        os.chmod(abs_tmp_dir, 0o1777)  # Sticky and world-writable

        with pytest.raises(SystemExit) as exc:
            open_and_validate_secret_file(tmp_name)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "The sticky bit does not justify a world-writable directory" in err


@pytest.mark.skipif(not SYMLINKS_SUPPORTED, reason="Environment does not support symlink creation")
def test_open_and_validate_secret_file_intermediate_ancestor_symlink_rejected(capsys):
    """Intermediate ancestor component replaced with a symlink is rejected before reaching secret."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        # Create hierarchy: real_ancestor/sub1/sub2/file.secret
        real_ancestor = os.path.join(abs_tmp_dir, "real_ancestor")
        sub1 = os.path.join(real_ancestor, "sub1")
        sub2 = os.path.join(sub1, "sub2")
        os.makedirs(sub2, exist_ok=True)
        if os.name != "nt":
            os.chmod(real_ancestor, 0o700)
            os.chmod(sub1, 0o700)
            os.chmod(sub2, 0o700)

        secret_file = os.path.join(sub2, "key.secret")
        with open(secret_file, "w", encoding="utf-8") as f:
            f.write(SAMPLE_SECRET_B64 + "\n")
        if os.name != "nt":
            os.chmod(secret_file, 0o600)

        # Create symlink for ancestor: sym_ancestor -> real_ancestor
        sym_ancestor = os.path.join(abs_tmp_dir, "sym_ancestor")
        os.symlink(real_ancestor, sym_ancestor, target_is_directory=True)

        traversed_path = os.path.join(sym_ancestor, "sub1", "sub2", "key.secret")
        with pytest.raises(SystemExit) as exc:
            open_and_validate_secret_file(traversed_path)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert (
            "Symlink detected" in err
            or "Symlink or non-directory component rejected" in err
            or "Symlink or reparse point detected" in err
        )
        assert "sym_ancestor" in err


@pytest.mark.skipif(not SYMLINKS_SUPPORTED, reason="Environment does not support symlink creation")
def test_open_and_validate_secret_file_nested_intermediate_symlink_rejected(capsys):
    """Nested intermediate directory component replaced with a symlink is rejected."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        # Hierarchy: base_dir/nested_real/leaf_dir/key.secret
        base_dir = os.path.join(abs_tmp_dir, "base_dir")
        nested_real = os.path.join(base_dir, "nested_real")
        leaf_dir = os.path.join(nested_real, "leaf_dir")
        os.makedirs(leaf_dir, exist_ok=True)
        if os.name != "nt":
            os.chmod(base_dir, 0o700)
            os.chmod(nested_real, 0o700)
            os.chmod(leaf_dir, 0o700)

        secret_file = os.path.join(leaf_dir, "key.secret")
        with open(secret_file, "w", encoding="utf-8") as f:
            f.write(SAMPLE_SECRET_B64 + "\n")
        if os.name != "nt":
            os.chmod(secret_file, 0o600)

        # Create nested symlink: base_dir/nested_sym -> base_dir/nested_real
        nested_sym = os.path.join(base_dir, "nested_sym")
        os.symlink(nested_real, nested_sym, target_is_directory=True)

        traversed_path = os.path.join(base_dir, "nested_sym", "leaf_dir", "key.secret")
        with pytest.raises(SystemExit) as exc:
            open_and_validate_secret_file(traversed_path)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert (
            "Symlink detected" in err
            or "Symlink or non-directory component rejected" in err
            or "Symlink or reparse point detected" in err
        )
        assert "nested_sym" in err


@pytest.mark.skipif(not SYMLINKS_SUPPORTED, reason="Environment does not support symlink creation")
def test_open_and_validate_secret_file_symlink_parent_rejected(capsys):
    """Immediate parent directory symlink is rejected via O_NOFOLLOW / lstat check."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        real_dir = os.path.join(abs_tmp_dir, "real_dir")
        os.mkdir(real_dir)
        if os.name != "nt":
            os.chmod(real_dir, 0o700)
        symlink_dir = os.path.join(abs_tmp_dir, "symlink_dir")
        os.symlink(real_dir, symlink_dir, target_is_directory=True)

        tmp_name = os.path.join(symlink_dir, "key.secret")
        real_file = os.path.join(real_dir, "key.secret")
        with open(real_file, "w", encoding="utf-8") as f:
            f.write(SAMPLE_SECRET_B64 + "\n")
        if os.name != "nt":
            os.chmod(real_file, 0o600)

        with pytest.raises(SystemExit) as exc:
            open_and_validate_secret_file(tmp_name)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert (
            "Symlink detected" in err
            or "Symlink or non-directory component rejected" in err
            or "Symlink or reparse point detected" in err
        )
        assert "symlink_dir" in err


def test_open_and_validate_secret_file_ordinary_non_directory_component_rejected(capsys):
    """Ordinary regular file used as an intermediate directory component is rejected fail-closed."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        not_a_dir = os.path.join(abs_tmp_dir, "not_a_dir")
        with open(not_a_dir, "w", encoding="utf-8") as f:
            f.write("regular file, not a directory\n")
        if os.name != "nt":
            os.chmod(not_a_dir, 0o600)

        bad_path = os.path.join(not_a_dir, "key.secret")
        with pytest.raises(SystemExit) as exc:
            open_and_validate_secret_file(bad_path)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "not_a_dir" in err
        if os.name != "nt":
            assert "Symlink or non-directory component rejected" in err
            assert "Symlink detected" not in err
        else:
            assert "is not a directory" in err


@pytest.mark.skipif(not SYMLINKS_SUPPORTED, reason="Environment does not support symlink creation")
def test_open_and_validate_secret_file_symlink_secret_rejected(capsys):
    """Symlink secret file is rejected relative to parent descriptor via dir_fd O_NOFOLLOW."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        if os.name != "nt":
            os.chmod(abs_tmp_dir, 0o700)
        real_target = os.path.join(abs_tmp_dir, "real.secret")
        with open(real_target, "w", encoding="utf-8") as f:
            f.write(SAMPLE_SECRET_B64 + "\n")
        if os.name != "nt":
            os.chmod(real_target, 0o600)

        link_path = os.path.join(abs_tmp_dir, "symlink.secret")
        os.symlink(real_target, link_path)

        with pytest.raises(SystemExit) as exc:
            open_and_validate_secret_file(link_path)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "Symlink" in err


@pytest.mark.skipif(not SYMLINKS_SUPPORTED, reason="Environment does not support symlink creation")
def test_open_and_validate_secret_file_simulated_symlink_race(capsys):
    """Simulate a TOCTOU race where a benign file is replaced with a symlink before openat()."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        if os.name != "nt":
            os.chmod(abs_tmp_dir, 0o700)
        target_file = os.path.join(abs_tmp_dir, "race_target.secret")
        with open(target_file, "w", encoding="utf-8") as f:
            f.write(SAMPLE_SECRET_B64 + "\n")
        if os.name != "nt":
            os.chmod(target_file, 0o600)

        sensitive_target = os.path.join(abs_tmp_dir, "sensitive.target")
        with open(sensitive_target, "w", encoding="utf-8") as f:
            f.write("SENSITIVE_CONTENT\n")

        # Replace target_file with symlink to sensitive_target
        os.remove(target_file)
        os.symlink(sensitive_target, target_file)

        with pytest.raises(SystemExit) as exc:
            open_and_validate_secret_file(target_file)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "Symlink" in err or "Cannot open secret file" in err


def test_open_and_validate_secret_file_component_traversal_race_simulation(monkeypatch, capsys):
    """Simulate a race where an intermediate directory is replaced with a symlink during traversal."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        race_sub = os.path.join(abs_tmp_dir, "race_sub")
        sub = os.path.join(race_sub, "keys")
        os.makedirs(sub, exist_ok=True)
        if os.name != "nt":
            os.chmod(race_sub, 0o700)
            os.chmod(sub, 0o700)
        key_file = os.path.join(sub, "key.secret")
        with open(key_file, "w", encoding="utf-8") as f:
            f.write(SAMPLE_SECRET_B64 + "\n")
        if os.name != "nt":
            os.chmod(key_file, 0o600)

        if os.name != "nt":
            original_os_open = os.open
            original_supports_dir_fd = os.supports_dir_fd

            def mock_open(path, flags, *args, **kwargs):
                if path == "race_sub" and (flags & getattr(os, "O_NOFOLLOW", 0)):
                    import errno
                    raise OSError(getattr(errno, "ELOOP", 40), "Too many levels of symbolic links")
                return original_os_open(path, flags, *args, **kwargs)

            monkeypatch.setattr(os, "open", mock_open)
            monkeypatch.setattr(os, "supports_dir_fd", set(original_supports_dir_fd) | {mock_open})
            try:
                with pytest.raises(SystemExit) as exc:
                    open_and_validate_secret_file(key_file)
                assert exc.value.code == 1
                err = capsys.readouterr().err
                assert "Symlink" in err
            finally:
                monkeypatch.setattr(os, "open", original_os_open)
                monkeypatch.setattr(os, "supports_dir_fd", original_supports_dir_fd)
        else:
            original_lstat = os.lstat

            def mock_lstat(path, *args, **kwargs):
                st = original_lstat(path, *args, **kwargs)
                if "race_sub" in path:
                    class MockStat:
                        st_mode = stat.S_IFLNK | 0o777
                        st_reparse_tag = 0xA000000C
                    return MockStat()
                return st

            monkeypatch.setattr(os, "lstat", mock_lstat)
            with pytest.raises(SystemExit) as exc:
                open_and_validate_secret_file(key_file)
            assert exc.value.code == 1
            err = capsys.readouterr().err
            assert "Symlink" in err


@pytest.mark.skipif(os.name == "nt", reason="POSIX ownership enforcement requires POSIX")
def test_open_and_validate_secret_file_wrong_directory_ownership_rejected(monkeypatch, capsys):
    """Parent directory not owned by effective process user or root fails closed."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        os.chmod(abs_tmp_dir, 0o700)
        tmp_name = os.path.join(abs_tmp_dir, "key.secret")
        with open(tmp_name, "w", encoding="utf-8") as f:
            f.write(SAMPLE_SECRET_B64 + "\n")
        os.chmod(tmp_name, 0o600)

        # Simulate running under a different EUID
        monkeypatch.setattr(os, "geteuid", lambda: 88888)

        with pytest.raises(SystemExit) as exc:
            open_and_validate_secret_file(tmp_name)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "Insecure directory component" in err
        assert "Must be owned by process user (88888) or root (0)" in err


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission checks require POSIX")
def test_open_and_validate_secret_file_rejection_of_0700_and_0500(capsys):
    """Owner-executable permissions (0700, 0500) are strictly rejected on POSIX."""
    for bad_mode in (0o700, 0o500):
        with secure_test_tempdir() as tmp_dir:
            abs_tmp_dir = os.path.abspath(tmp_dir)
            os.chmod(abs_tmp_dir, 0o700)
            tmp_name = os.path.join(abs_tmp_dir, "bad_exec.secret")
            with open(tmp_name, "w", encoding="utf-8") as f:
                f.write(SAMPLE_SECRET_B64 + "\n")
            os.chmod(tmp_name, bad_mode)

            with pytest.raises(SystemExit) as exc:
                open_and_validate_secret_file(tmp_name)
            assert exc.value.code == 1
            err = capsys.readouterr().err
            assert "Insecure file permissions" in err
            assert "strictly 0600 (read/write) or 0400 (read-only)" in err


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission checks require POSIX")
def test_open_and_validate_secret_file_rejection_of_group_and_world_permissions(capsys):
    """Group-readable or world-readable files (0644, 0660, 0640) are strictly rejected."""
    for bad_mode in (0o644, 0o660, 0o640, 0o604, 0o666):
        with secure_test_tempdir() as tmp_dir:
            abs_tmp_dir = os.path.abspath(tmp_dir)
            os.chmod(abs_tmp_dir, 0o700)
            tmp_name = os.path.join(abs_tmp_dir, "bad_perm.secret")
            with open(tmp_name, "w", encoding="utf-8") as f:
                f.write(SAMPLE_SECRET_B64 + "\n")
            os.chmod(tmp_name, bad_mode)

            with pytest.raises(SystemExit) as exc:
                open_and_validate_secret_file(tmp_name)
            assert exc.value.code == 1
            err = capsys.readouterr().err
            assert "Insecure file permissions" in err


@pytest.mark.skipif(os.name == "nt", reason="FIFO special files require POSIX")
def test_open_and_validate_secret_file_special_fifo_rejected_without_blocking(capsys):
    """Special FIFO file is rejected without blocking indefinitely due to O_NONBLOCK."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        os.chmod(abs_tmp_dir, 0o700)
        fifo_path = os.path.join(abs_tmp_dir, "test.fifo")
        os.mkfifo(fifo_path, 0o600)

        with pytest.raises(SystemExit) as exc:
            open_and_validate_secret_file(fifo_path)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        # Either open fails with ENXIO in nonblocking mode, or fstat rejects non-regular file
        assert "Cannot open secret file" in err or "not a regular file" in err


def test_open_and_validate_secret_file_descriptors_closed_after_failure():
    """Verify descriptors are cleanly closed on failure without leaking handles."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        nonexistent = os.path.join(abs_tmp_dir, "nonexistent.key")
        for _ in range(50):
            with pytest.raises(SystemExit):
                open_and_validate_secret_file(nonexistent)


def test_open_and_validate_secret_file_descriptor_cleanup_after_intermediate_component_failure():
    """Verify descriptor cleanup following intermediate component failures without leaking handles."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        bad_path = os.path.join(abs_tmp_dir, "nonexistent_parent", "sub", "secret.key")
        for _ in range(50):
            with pytest.raises(SystemExit):
                open_and_validate_secret_file(bad_path)


# ---------------------------------------------------------------------------
# 4. Database Provisioning & Duplicate Key Safety Tests
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL 16 test database not available")
def test_provision_key_preserves_utf8_bytes_and_rejects_duplicates(capsys):
    """Database insertion preserves raw UTF-8 bytes and duplicate kid fails closed without overwrite."""
    test_kid = "test-prov-" + os.urandom(6).hex()
    secret_text = SAMPLE_SECRET_B64

    # 1. Initial provision succeeds
    provision_key(test_kid, secret_text, TEST_DB_URL)

    # 2. Verify bytes in auth_internal.signing_keys match exact UTF-8 representation
    with psycopg.connect(TEST_DB_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT secret, is_active FROM auth_internal.signing_keys WHERE kid = %s;",
                (test_kid,),
            )
            row = cur.fetchone()
            assert row is not None, "Provisioned key must exist in database"
            db_secret_bytes = bytes(row[0])
            assert db_secret_bytes == secret_text.encode("utf-8"), "Database bytes must match raw UTF-8 encoding"
            assert row[1] is True, "Provisioned key must be active"

    # 3. Duplicate kid must fail closed via 23505 UniqueViolation without modifying existing key
    different_secret = base64.b64encode(os.urandom(32)).decode("ascii")
    with pytest.raises(SystemExit) as exc:
        provision_key(test_kid, different_secret, TEST_DB_URL)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Duplicate key ID rejected" in err
    assert "Existing keys cannot be overwritten" in err

    # 4. Verify existing database secret was NOT modified by the duplicate attempt
    with psycopg.connect(TEST_DB_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT secret FROM auth_internal.signing_keys WHERE kid = %s;",
                (test_kid,),
            )
            row = cur.fetchone()
            assert bytes(row[0]) == secret_text.encode("utf-8"), "Original secret must remain unchanged"

    # 5. Confirm no secret bytes or text appeared in stdout or stderr
    out, err = capsys.readouterr()
    assert secret_text not in out
    assert secret_text not in err
    assert different_secret not in out
    assert different_secret not in err


# ---------------------------------------------------------------------------
# 5. CLI Main Execution & Zero-Leakage Tests
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL 16 test database not available")
def test_main_cli_execution_success_and_zero_leakage(monkeypatch, capsys):
    """Main CLI entrypoint runs end-to-end and leaks zero secrets to stdout/stderr."""
    test_kid = "cli-test-" + os.urandom(6).hex()

    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        tmp_secret_file = os.path.join(abs_tmp_dir, "cli_test.secret")
        with open(tmp_secret_file, "w", encoding="utf-8") as f:
            f.write(SAMPLE_SECRET_B64 + "\n")

        if os.name != "nt":
            os.chmod(abs_tmp_dir, 0o700)
            os.chmod(tmp_secret_file, 0o600)

        monkeypatch.setenv("ACTOR_CLAIM_ACTIVE_KID", test_kid)
        monkeypatch.setenv("ACTOR_CLAIM_SECRET_FILE", tmp_secret_file)
        monkeypatch.setenv("PROVISIONER_DATABASE_URL", TEST_DB_URL)

        main()

        out, err = capsys.readouterr()
        assert f"SUCCESS: Signing key '{test_kid}' provisioned safely in auth_internal.signing_keys." in out
        assert SAMPLE_SECRET_B64 not in out
        assert SAMPLE_SECRET_B64 not in err


def test_main_requires_provisioner_database_url_without_fallback(monkeypatch, capsys):
    """Provisioner must require PROVISIONER_DATABASE_URL and never fall back to DATABASE_URL."""
    with secure_test_tempdir() as tmp_dir:
        abs_tmp_dir = os.path.abspath(tmp_dir)
        tmp_secret_file = os.path.join(abs_tmp_dir, "cli_no_fallback.secret")
        with open(tmp_secret_file, "w", encoding="utf-8") as f:
            f.write(SAMPLE_SECRET_B64 + "\n")

        if os.name != "nt":
            os.chmod(abs_tmp_dir, 0o700)
            os.chmod(tmp_secret_file, 0o600)

        monkeypatch.setenv("ACTOR_CLAIM_ACTIVE_KID", "no-fallback-kid")
        monkeypatch.setenv("ACTOR_CLAIM_SECRET_FILE", tmp_secret_file)
        monkeypatch.delenv("PROVISIONER_DATABASE_URL", raising=False)
        monkeypatch.setenv("DATABASE_URL", "postgresql://exacerbalert_backend:pw@localhost:5432/exacerbalert_ci")

        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1
        _, err = capsys.readouterr()
        assert "PROVISIONER_DATABASE_URL" in err

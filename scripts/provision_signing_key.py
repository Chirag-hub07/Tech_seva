#!/usr/bin/env python3
"""Provision an actor-claim HMAC signing key into auth_internal.signing_keys.

Operates as a standalone utility for database administrators and CI/CD pipelines.
Enforces descriptor-relative parent-directory validation (dir_fd), strict 0600/0400
file permissions, parent-directory trust policies, fail-closed configuration,
parameterized SQL insertion, and non-destructive rotation semantics (duplicate key IDs
fail explicitly with 23505).
"""

from __future__ import annotations

import base64
import errno
import os
import re
import stat
import sys
from typing import NoReturn

try:
    import psycopg
    from psycopg.errors import UniqueViolation
except ImportError:
    psycopg = None
    UniqueViolation = None


def fail_closed(msg: str) -> NoReturn:
    """Print an error message to stderr and exit with non-zero status.

    Guarantees no secret material or stack traces with secret variables are printed.
    """
    sys.stderr.write(f"PROVISIONING ERROR: {msg}\n")
    sys.exit(1)


def validate_key_id(kid: str | None) -> str:
    """Validate mandatory Key ID format and length."""
    if not kid or not kid.strip():
        fail_closed("ACTOR_CLAIM_ACTIVE_KID environment variable is mandatory and cannot be empty.")

    kid_clean = kid.strip()
    if not re.match(r"^[a-zA-Z0-9_-]+$", kid_clean):
        fail_closed(f"Invalid key ID format: '{kid_clean}'. Must match ^[a-zA-Z0-9_-]+$.")
    if len(kid_clean) > 64:
        fail_closed(f"Key ID exceeds maximum length of 64 characters: length={len(kid_clean)}.")
    return kid_clean


def open_and_validate_secret_file(file_path: str) -> str:
    """Open and validate secret file using component-by-component directory traversal.

    Enforces component-by-component directory traversal starting from root (/):
    1. Require an absolute secret-file path.
    2. Open / as the initial trusted directory descriptor (POSIX).
    3. Traverse each directory component relative to the previously opened directory descriptor.
    4. Apply O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC to each component.
    5. Reject symbolic links, unexpected directory types, and unavailable required primitives.
    6. Validate ownership and reject group/world-writable directories according to documented policy.
    7. Open only the filename relative to the validated parent directory descriptor using dir_fd.
    8. Apply O_NOFOLLOW, O_CLOEXEC, and O_NONBLOCK.
    9. Inspect opened secret descriptor using os.fstat().
    10. Verify regular-file type, ownership, nonempty content, and exact 0600 or 0400 permissions.
    11. Read secret from that exact descriptor without reopening any path.
    12. Strictly reject unexpected internal whitespace or additional line breaks.
    """
    if not file_path or not file_path.strip():
        fail_closed("Secret file path cannot be empty.")

    file_path = file_path.strip()

    # 1. Require an absolute secret-file path
    if not os.path.isabs(file_path):
        fail_closed(f"Secret file path must be an absolute path: '{file_path}'.")

    cleaned_path = file_path.rstrip("/\\")
    if not cleaned_path:
        fail_closed(f"Secret file path cannot be the root directory: '{file_path}'.")

    # Platform primitive requirements: Fail closed if POSIX production environment lacks primitives
    if os.name == "posix":
        if not hasattr(os, "O_DIRECTORY"):
            fail_closed("Required primitive O_DIRECTORY is unavailable on this POSIX platform.")
        if not hasattr(os, "O_NOFOLLOW"):
            fail_closed("Required primitive O_NOFOLLOW is unavailable on this POSIX platform.")
        if os.open not in os.supports_dir_fd:
            fail_closed("Required primitive dir_fd for os.open() is unavailable on this POSIX platform.")

    env_owner = os.environ.get("ALLOWED_SECRET_OWNER_UID")
    current_fd = None
    secret_fd = None
    secret_fd_owned = False

    try:
        if os.name != "nt":
            # POSIX Component-by-Component Traversal starting from root '/'
            parts = [c for c in cleaned_path.split("/") if c]
            if any(c == "." or c == ".." for c in parts):
                fail_closed(f"Path traversal tokens ('.', '..') are forbidden in secret file path: '{file_path}'.")
            if not parts:
                fail_closed(f"Secret file path '{file_path}' has no valid filename component.")

            dir_components = parts[:-1]
            filename = parts[-1]

            # 2. Open / as the initial trusted directory descriptor
            root_flags = os.O_RDONLY
            if hasattr(os, "O_DIRECTORY"):
                root_flags |= os.O_DIRECTORY
            if hasattr(os, "O_CLOEXEC"):
                root_flags |= os.O_CLOEXEC

            try:
                current_fd = os.open("/", root_flags)
            except OSError as err:
                fail_closed(f"Cannot open root directory '/': {err.strerror}")

            try:
                root_st = os.fstat(current_fd)
            except OSError as err:
                fail_closed(f"Failed to fstat root directory: {err.strerror}")

            if not stat.S_ISDIR(root_st.st_mode):
                fail_closed("Root path '/' is not a directory.")

            current_euid = os.geteuid()
            allowed_uids = {current_euid, 0}
            if env_owner:
                try:
                    allowed_uids.add(int(env_owner))
                except ValueError:
                    pass

            if root_st.st_uid not in allowed_uids:
                fail_closed(
                    f"Insecure root directory ownership: UID={root_st.st_uid}. "
                    f"Must be owned by process user ({current_euid}) or root (0)."
                )

            if stat.S_IMODE(root_st.st_mode) & 0o022 != 0:
                fail_closed("Insecure root directory: root must not be group-writable or world-writable.")

            # 3 & 4. Traverse each directory component relative to previously opened directory descriptor
            comp_flags = os.O_RDONLY
            if hasattr(os, "O_DIRECTORY"):
                comp_flags |= os.O_DIRECTORY
            if hasattr(os, "O_NOFOLLOW"):
                comp_flags |= os.O_NOFOLLOW
            if hasattr(os, "O_CLOEXEC"):
                comp_flags |= os.O_CLOEXEC

            accum_path = "/"
            for comp in dir_components:
                accum_path = f"{accum_path.rstrip('/')}/{comp}"
                try:
                    next_fd = os.open(comp, comp_flags, dir_fd=current_fd)
                except OSError as err:
                    if err.errno == getattr(errno, "ELOOP", 40):
                        fail_closed(
                            f"Symlink detected in directory component '{comp}' of path '{file_path}'. "
                            "Symbolic links in directory components are strictly forbidden."
                        )
                    if err.errno == getattr(errno, "ENOTDIR", 20):
                        fail_closed(
                            f"Symlink or non-directory component rejected for '{comp}' in '{file_path}'. "
                            "Every directory component must be an actual directory, not a symlink or file."
                        )
                    fail_closed(f"Cannot access directory component '{comp}' in '{file_path}': {err.strerror}")

                # Safely close previous directory descriptor before advancing
                try:
                    os.close(current_fd)
                except OSError:
                    pass
                current_fd = next_fd

                # 5 & 6. Inspect descriptor, require regular directory, validate ownership and permissions
                try:
                    comp_st = os.fstat(current_fd)
                except OSError as err:
                    fail_closed(f"Failed to fstat directory component '{comp}': {err.strerror}")

                if not stat.S_ISDIR(comp_st.st_mode):
                    fail_closed(f"Path component '{comp}' in '{file_path}' is not a directory.")

                if comp_st.st_uid not in allowed_uids:
                    fail_closed(
                        f"Insecure directory component '{comp}' in '{file_path}': owner UID={comp_st.st_uid}. "
                        f"Must be owned by process user ({current_euid}) or root (0)."
                    )

                comp_perm = stat.S_IMODE(comp_st.st_mode)
                if comp_perm & 0o022 != 0:
                    fail_closed(
                        f"Insecure directory component '{comp}' in '{file_path}': mode={oct(comp_perm)}. "
                        "Directory component must not be group-writable or world-writable. "
                        "The sticky bit does not justify a world-writable directory for cryptographic secrets."
                    )

            # 7 & 8. Open the final secret filename relative to validated parent descriptor
            file_flags = os.O_RDONLY
            if hasattr(os, "O_CLOEXEC"):
                file_flags |= os.O_CLOEXEC
            if hasattr(os, "O_NOFOLLOW"):
                file_flags |= os.O_NOFOLLOW
            if hasattr(os, "O_NONBLOCK"):
                file_flags |= os.O_NONBLOCK

            try:
                secret_fd = os.open(filename, file_flags, dir_fd=current_fd)
            except OSError as err:
                if err.errno == getattr(errno, "ELOOP", 40):
                    fail_closed(
                        f"Symlink detected in secret file '{filename}' of path '{file_path}'. "
                        "Symbolic links are strictly forbidden for signing key secret files."
                    )
                fail_closed(f"Cannot open secret file '{filename}' in validated directory '{accum_path}': {err.strerror}")

            # Parent descriptor can be closed immediately after opening secret file
            try:
                os.close(current_fd)
            except OSError:
                pass
            current_fd = None

        else:
            # Windows fallback: directory descriptors and dir_fd unsupported by Windows C runtime.
            # Traverse and validate each intermediate directory component using os.lstat()
            drive, rest = os.path.splitdrive(cleaned_path)
            raw_components = [c for c in rest.replace("\\", "/").split("/") if c]
            if any(c == "." or c == ".." for c in raw_components):
                fail_closed(f"Path traversal tokens ('.', '..') are forbidden in secret file path: '{file_path}'.")
            if not raw_components:
                fail_closed(f"Secret file path '{file_path}' has no valid filename component.")

            dir_components = raw_components[:-1]
            filename = raw_components[-1]

            accum_path = drive + "\\" if drive else "\\"
            for comp in dir_components:
                accum_path = os.path.join(accum_path, comp)
                try:
                    comp_st = os.lstat(accum_path)
                except OSError as err:
                    fail_closed(f"Cannot inspect directory component '{comp}' in '{file_path}': {err.strerror}")

                if stat.S_ISLNK(comp_st.st_mode) or getattr(comp_st, "st_reparse_tag", 0) != 0:
                    fail_closed(
                        f"Symlink or reparse point detected in directory component '{comp}' of path '{file_path}'. "
                        "Symbolic links in directory components are strictly forbidden."
                    )

                if not stat.S_ISDIR(comp_st.st_mode):
                    fail_closed(f"Path component '{comp}' in '{file_path}' is not a directory.")

            # Validate final secret file using os.lstat() before opening
            try:
                file_lstat = os.lstat(file_path)
            except OSError as err:
                fail_closed(f"Cannot open secret file '{file_path}': {err.strerror}")

            if stat.S_ISLNK(file_lstat.st_mode) or getattr(file_lstat, "st_reparse_tag", 0) != 0:
                fail_closed(f"Symlink or reparse point detected in secret file '{file_path}'.")

            file_flags = os.O_RDONLY
            if hasattr(os, "O_BINARY"):
                file_flags |= os.O_BINARY

            try:
                secret_fd = os.open(file_path, file_flags)
            except OSError as err:
                fail_closed(f"Cannot open secret file '{file_path}': {err.strerror}")

        # 9 & 10. Inspect opened secret descriptor using os.fstat()
        try:
            st = os.fstat(secret_fd)
        except OSError as err:
            fail_closed(f"Failed to fstat secret file descriptor: {err.strerror}")

        # 11. Verify regular file, non-empty, ownership, and exact 0600 or 0400 permissions
        if not stat.S_ISREG(st.st_mode):
            fail_closed(f"Secret file '{file_path}' is not a regular file (type={oct(stat.S_IFMT(st.st_mode))}).")

        if st.st_size == 0:
            fail_closed(f"Secret file '{file_path}' is empty (0 bytes).")

        if os.name != "nt":
            mode = st.st_mode
            if mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
                fail_closed(f"Insecure file mode on '{file_path}': setuid/setgid/sticky bits are forbidden.")

            perm = stat.S_IMODE(mode)
            # Accept strictly 0600 (read/write by owner) or 0400 (read-only by owner)
            # Rejects 0700, 0500, group permissions, world permissions, etc.
            if perm not in (0o600, 0o400):
                fail_closed(
                    f"Insecure file permissions on '{file_path}': mode={oct(perm)}. "
                    "Permissions must be strictly 0600 (read/write) or 0400 (read-only). "
                    "Execute bits, group access, and world access are strictly forbidden."
                )

            if not (perm & stat.S_IRUSR):
                fail_closed(f"Secret file '{file_path}' is missing owner-read permission: mode={oct(perm)}.")

            current_euid = os.geteuid()
            allowed_uids = {current_euid, 0}
            if env_owner:
                try:
                    allowed_uids.add(int(env_owner))
                except ValueError:
                    pass

            if st.st_uid not in allowed_uids:
                fail_closed(
                    f"Insecure file ownership on '{file_path}': owner UID={st.st_uid}. "
                    f"Must be owned by current process EUID ({current_euid}) or root (0)."
                )

        # 12. Read secret from descriptor without reopening any path
        try:
            with os.fdopen(secret_fd, "r", encoding="utf-8") as f:
                secret_fd_owned = True
                content = f.read()
        except Exception as err:
            fail_closed(f"Failed to read from secret file descriptor: {type(err).__name__}")

    finally:
        if current_fd is not None:
            try:
                os.close(current_fd)
            except OSError:
                pass
        if secret_fd is not None and not secret_fd_owned:
            try:
                os.close(secret_fd)
            except OSError:
                pass

    # Line terminator handling: strip exactly one trailing \r\n or \n
    if content.endswith("\r\n"):
        secret_str = content[:-2]
    elif content.endswith("\n"):
        secret_str = content[:-1]
    else:
        secret_str = content

    if not secret_str:
        fail_closed("Secret file contains only line terminators.")

    # Reject unexpected internal whitespace or additional line breaks
    if any(c.isspace() for c in secret_str):
        fail_closed(
            "Secret contains invalid internal whitespace or additional line breaks. "
            "Base64 secret material must not contain internal whitespace."
        )

    return secret_str


def validate_secret_format_and_length(secret_str: str) -> None:
    """Validate secret length and Base64 structure.

    Decoded Base64 material must contain at least 32 bytes.
    Cryptographic entropy is established by generating the source material with a CSPRNG;
    format and length validation do not prove entropy.
    """
    raw_utf8_bytes = secret_str.encode("utf-8")
    if len(raw_utf8_bytes) < 32:
        fail_closed(f"Secret string is too short: {len(raw_utf8_bytes)} UTF-8 bytes (minimum 32 bytes required).")

    try:
        decoded = base64.b64decode(secret_str, validate=True)
    except Exception:
        fail_closed("Secret is not valid Base64-encoded material.")

    if len(decoded) < 32:
        fail_closed(
            f"Decoded Base64 material is too short: {len(decoded)} bytes (minimum 32 bytes required). "
            "Decoded Base64 material must contain at least 32 bytes. "
            "Cryptographic entropy is established by generating the source material with a CSPRNG; "
            "format and length validation do not prove entropy."
        )


def provision_key(kid: str, secret_str: str, database_url: str) -> None:
    """Insert key into auth_internal.signing_keys via parameterized SQL.

    Fails closed with UniqueViolation (23505) if kid already exists.
    Never prints or leaks the secret in error messages or logs.
    """
    if psycopg is None:
        fail_closed("psycopg library is required for database operations.")

    insert_sql = """
        INSERT INTO auth_internal.signing_keys (
            kid,
            secret,
            is_active,
            created_at,
            expires_at
        ) VALUES (
            %s,
            pg_catalog.convert_to(%s, 'UTF8'),
            true,
            NOW(),
            NOW() + INTERVAL '90 days'
        );
    """
    try:
        with psycopg.connect(database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(insert_sql, (kid, secret_str))
            conn.commit()
    except Exception as err:
        if UniqueViolation is not None and isinstance(err, UniqueViolation):
            fail_closed(
                f"Duplicate key ID rejected: A signing key with kid='{kid}' already exists in auth_internal.signing_keys. "
                "Key rotation requires a new, unique key identifier. Existing keys cannot be overwritten."
            )
        err_msg = str(err).lower()
        if "unique" in err_msg or "23505" in err_msg:
            fail_closed(
                f"Duplicate key ID rejected: A signing key with kid='{kid}' already exists in auth_internal.signing_keys. "
                "Key rotation requires a new, unique key identifier. Existing keys cannot be overwritten."
            )
        fail_closed(f"Database operation failed: {type(err).__name__}")


def main() -> None:
    """Main entrypoint for key provisioner."""
    raw_kid = os.environ.get("ACTOR_CLAIM_ACTIVE_KID")
    kid = validate_key_id(raw_kid)

    secret_file = os.environ.get("ACTOR_CLAIM_SECRET_FILE", "/etc/exacerbalert/signing_key.secret")
    secret_str = open_and_validate_secret_file(secret_file)
    validate_secret_format_and_length(secret_str)

    database_url = os.environ.get("PROVISIONER_DATABASE_URL")
    if not database_url:
        fail_closed("PROVISIONER_DATABASE_URL environment variable is mandatory and cannot be empty.")

    provision_key(kid, secret_str, database_url)
    print(f"SUCCESS: Signing key '{kid}' provisioned safely in auth_internal.signing_keys.")


if __name__ == "__main__":
    main()

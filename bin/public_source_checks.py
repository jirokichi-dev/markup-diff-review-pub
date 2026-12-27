"""公開用ファイルの集合・hash・禁止情報・Git metadataをオフライン検査する。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
import unicodedata
from typing import Iterable
import zipfile

MANIFEST = "public-files.json"
PATTERNS = (
    ("issue-reference", rb"\bDEV-[0-9]+\b"),
    ("internal-service", rb"https?://[^\s/]+\.atlassian\.net\b"),
    ("private-key", rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    (
        "credential",
        rb"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|AKIA[A-Z0-9]{16})\b",
    ),
)


class PublicSourceError(ValueError):
    """検出値を含めず分類と安全な位置だけを報告する。"""

    def __init__(self, code: str, path: str = "", line: int | None = None):
        """codeと公開可能なpath/lineから、値を再掲しないエラーを作る。"""
        self.code = code
        super().__init__(f"{code}: {path}" + (f":{line}" if line else ""))


def digest(data: bytes) -> str:
    """dataのSHA-256を返す。"""
    return hashlib.sha256(data).hexdigest()


def safe_name(name: str) -> str:
    """nameがOS間で安全な相対通常ファイル名であることを確認する。"""
    parts = PurePosixPath(name).parts
    if (
        not parts
        or PurePosixPath(name).is_absolute()
        or "/".join(parts) != name
        or "\\" in name
        or ":" in name
        or any(ord(char) < 32 for char in name)
        or any(
            part in (".", "..")
            or part.casefold() in (".git", ".hg", ".svn")
            or part.endswith((".", " "))
            or re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", part)
            for part in parts
        )
    ):
        raise PublicSourceError("unsafe-path")
    return name


def check_names(names: Iterable[str]) -> None:
    """namesの親を含め、大小文字・Unicode正規化の衝突を拒否する。"""
    prefixes: dict[str, str] = {}
    files: set[str] = set()
    for name in names:
        safe_name(name)
        if name in files:
            raise PublicSourceError("duplicate-path")
        files.add(name)
        parts = PurePosixPath(name).parts
        for length in range(1, len(parts) + 1):
            prefix = "/".join(parts[:length])
            key = unicodedata.normalize("NFC", prefix).casefold()
            if key in prefixes and prefixes[key] != prefix:
                raise PublicSourceError("path-collision")
            prefixes[key] = prefix
    if any(
        str(parent) in files
        for name in files
        for parent in PurePosixPath(name).parents
        if str(parent) != "."
    ):
        raise PublicSourceError("file-directory-collision")


def scan_bytes(data: bytes, path: str, private: Iterable[bytes] = ()) -> None:
    """dataとpathを検査し、privateの固有値をエラーへ含めず拒否する。"""
    patterns = [
        (code, re.compile(pattern, re.IGNORECASE)) for code, pattern in PATTERNS
    ]
    for code, pattern in patterns:
        if pattern.search(path.encode()):
            raise PublicSourceError(code, "<redacted-path>")
        if match := pattern.search(data):
            raise PublicSourceError(code, path, data[: match.start()].count(b"\n") + 1)
    folded_data, folded_path = data.lower(), path.encode().lower()
    for value in private:
        if not value:
            continue
        folded_value = value.lower()
        if folded_value.startswith((b"github.com/", b"github.com:")):
            # owner/repoの境界を確認し、同じ接頭辞を持つ別のリポジトリを許可する。
            pattern = re.compile(
                re.escape(folded_value) + rb"(?:\.git)?(?![a-z0-9_.-])"
            )
            in_path = pattern.search(folded_path) is not None
            occurrence = pattern.search(folded_data)
            position = occurrence.start() if occurrence else -1
        else:
            in_path = folded_value in folded_path
            position = folded_data.find(folded_value)
        if in_path:
            raise PublicSourceError("private-source-information", "<redacted-path>")
        if position >= 0:
            raise PublicSourceError(
                "private-source-information", path, data[:position].count(b"\n") + 1
            )


def git(
    root: Path, *args: str, check: bool = True, payload: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    """rootでargsのGitへ任意のpayloadを標準入力で渡し、check時に失敗を拒否する。"""
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0"
    )
    result = subprocess.run(
        ["git", "-c", f"core.hooksPath={os.devnull}", *args],
        cwd=root,
        env=env,
        capture_output=True,
        input=payload,
    )
    if check and result.returncode:
        raise PublicSourceError("git-operation-failed")
    return result


def regular_file(root: Path, name: str) -> Path:
    """root内のnameについてsymlinkを辿らず通常ファイルを返す。"""
    safe_name(name)
    path = root
    for part in PurePosixPath(name).parts:
        path = path / part
        if path.is_symlink():
            raise PublicSourceError("symlink", name)
    if not path.is_file():
        raise PublicSourceError("missing-file", name)
    return path


def check_git_content(
    root: Path, entries: dict[str, str], manifest: dict, private: Iterable[bytes]
) -> None:
    """rootのstage entriesと全到達可能objectを調べ、manifestとの一致とprivate情報を確認する。"""
    historical = (
        git(root, "rev-list", "--objects", "--all", "--no-object-names")
        .stdout.decode()
        .splitlines()
    )
    object_ids = sorted({*entries.values(), *historical})
    if not object_ids:
        return
    query = ("\n".join(object_ids) + "\n").encode()
    headers = git(root, "cat-file", "--batch-check", payload=query).stdout.splitlines()
    if len(headers) != len(object_ids):
        raise PublicSourceError("git-object-list")
    total = 0
    for header in headers:
        parts = header.split()
        if len(parts) != 3 or not parts[2].isdigit():
            raise PublicSourceError("git-object-header")
        size = int(parts[2])
        total += size
        if size > 64 * 1024**2 or total > 512 * 1024**2:
            raise PublicSourceError("git-object-size-limit")
    raw = git(root, "cat-file", "--batch", payload=query).stdout
    position = 0
    blob_hashes: dict[str, str] = {}
    for expected in object_ids:
        end = raw.find(b"\n", position)
        parts = raw[position:end].split()
        if end < 0 or len(parts) != 3 or parts[0].decode() != expected:
            raise PublicSourceError("git-object-framing")
        size = int(parts[2])
        data = raw[end + 1 : end + 1 + size]
        position = end + size + 2
        if len(data) != size:
            raise PublicSourceError("git-object-framing")
        scan_bytes(data, "<git-object>", private)
        if parts[1] == b"blob":
            blob_hashes[expected] = digest(data)
        elif parts[1] == b"tree":
            children = []
            while data:
                boundary = data.find(b"\0")
                mode, name = data[:boundary].split(b" ", 1)
                if boundary < 0 or mode not in (b"40000", b"100644", b"100755"):
                    raise PublicSourceError("git-history-special-file")
                children.append(name.decode())
                data = data[boundary + 21 :]
            check_names(children)
    for name, oid in entries.items():
        expected_hash = (
            digest((root / MANIFEST).read_bytes())
            if name == MANIFEST
            else manifest[name]["sha256"]
        )
        if blob_hashes.get(oid) != expected_hash:
            raise PublicSourceError("staged-file-mismatch", name)


def check_links(root: Path, names: Iterable[str]) -> None:
    """rootの公開用README（日英）とdocsのnamesから、ローカル文書参照の欠落を検出する。"""
    root_readmes = {"README.adoc", "README.en.adoc"}
    for name in names:
        if not name.endswith((".md", ".adoc")) or (
            name not in root_readmes and not name.startswith("docs/")
        ):
            continue
        text = (root / name).read_text()
        targets = re.findall(r"(?:xref|link):([^\[\s]+)\[", text)
        targets.extend(re.findall(r"\]\(([^\s)]+)\)", text))
        for target in targets:
            if re.match(r"[a-zA-Z]+:", target) or target.startswith("#"):
                continue
            rooted = target.startswith(("{xref-root}", "{repo-file-root}"))
            target = (
                target.replace("{xref-root}", "")
                .replace("{repo-file-root}", "")
                .split("#", 1)[0]
            )
            if not target or "{" in target:
                continue
            resolved = ((root if rooted else (root / name).parent) / target).resolve()
            if not resolved.is_relative_to(root.resolve()) or not resolved.exists():
                raise PublicSourceError("missing-document-link", name)


def check_tree(
    root: Path,
    private: Iterable[bytes] = (),
    *,
    metadata: bool = True,
    repository_url: str | None = None,
) -> None:
    """rootの公開manifest・実ファイルと任意のprivate情報・Git metadataを照合する。"""
    manifest = json.loads(regular_file(root, MANIFEST).read_bytes())
    if not isinstance(manifest, dict) or manifest.get("schema") != 1:
        raise PublicSourceError("manifest-schema")
    names = list(manifest["files"])
    check_names([*names, MANIFEST])
    for name, entry in manifest["files"].items():
        scan_bytes(b"", name, private)
        path = regular_file(root, name)
        data = path.read_bytes()
        if digest(data) != entry["sha256"]:
            raise PublicSourceError("file-hash", name)
        if os.name != "nt" and bool(path.stat().st_mode & 0o111) != (
            entry["mode"] == 0o755
        ):
            raise PublicSourceError("file-mode", name)
        scan_bytes(data, name, private)
    scan_bytes((root / MANIFEST).read_bytes(), MANIFEST, private)
    check_links(root, names)
    if metadata and (root / ".git").exists():
        if (root / ".git").is_symlink() or not (root / ".git").is_dir():
            raise PublicSourceError("external-git-directory")
        if git(root, "rev-parse", "--is-shallow-repository").stdout.strip() == b"true":
            raise PublicSourceError("shallow-git-history", "fetch-depth: 0 required")
        entries = {}
        for record in git(root, "ls-files", "--stage", "-z").stdout.split(b"\0"):
            if not record:
                continue
            description, name = record.split(b"\t", 1)
            mode, oid, stage = description.decode().split()
            if mode not in ("100644", "100755") or stage != "0":
                raise PublicSourceError("unsupported-git-index")
            path = name.decode()
            expected_mode = manifest["files"].get(path, {}).get("mode", 0o644)
            if mode != ("100755" if expected_mode == 0o755 else "100644"):
                raise PublicSourceError("staged-file-mode", path)
            entries[path] = oid
        if set(entries) != {*names, MANIFEST}:
            raise PublicSourceError("git-file-set")
        check_git_content(root, entries, manifest["files"], private)
        remotes = git(root, "remote").stdout.decode().splitlines()
        if remotes:
            if not repository_url or remotes != ["origin"]:
                raise PublicSourceError("remote-not-configured-for-publication")
            actual = (
                git(root, "remote", "get-url", "--all", "origin")
                .stdout.decode()
                .splitlines()
            )
            if len(actual) != 1 or actual[0].removesuffix(
                ".git"
            ) != repository_url.removesuffix(".git"):
                raise PublicSourceError("public-remote-mismatch")
        history = git(root, "log", "--all", "--format=%an%n%ae%n%cn%n%ce%n%B").stdout
        tags = git(
            root,
            "for-each-ref",
            "--format=%(refname)%00%(contents)%00%(taggername)%00%(taggeremail)",
        ).stdout
        scan_bytes(history + tags, "<git-metadata>", private)
        identities = (
            git(root, "log", "--all", "--format=%P%x00%ae%x00%cn%x00%ce")
            .stdout.decode()
            .splitlines()
        )
        public_email = re.compile(r"[^\s@<>]+@users\.noreply\.github\.com")
        for identity in identities:
            parents, author_email, committer_name, committer_email = identity.split(
                "\0"
            )
            # GitHub上のマージで既存履歴に加わるサービスcommitterを許可する。
            github_merge = (
                len(parents.split()) == 2
                and committer_name == "GitHub"
                and committer_email == "noreply@github.com"
            )
            if not public_email.fullmatch(author_email) or not (
                github_merge or public_email.fullmatch(committer_email)
            ):
                raise PublicSourceError("non-public-git-email")
        tag_emails = (
            git(root, "for-each-ref", "--format=%(taggeremail)", "refs/tags")
            .stdout.decode()
            .splitlines()
        )
        if any(
            email
            and not re.fullmatch(r"<[^\s@<>]+@users\.noreply\.github\.com>", email)
            for email in tag_emails
        ):
            raise PublicSourceError("non-public-tag-email")


def scan_archive(path: Path, private: Iterable[bytes] = ()) -> dict[str, str]:
    """pathのZIP/wheel/sdistを展開せず、member名・特殊ファイル・本文のprivate情報を検査する。"""
    hashes: dict[str, str] = {}
    total = 0

    def member(name: str, data: bytes) -> None:
        """name/dataの通常memberを検査し、重複を拒否してhashを記録する。"""
        safe_name(name)
        if name in hashes:
            raise PublicSourceError("duplicate-archive-member")
        scan_bytes(data, name, private)
        hashes[name] = digest(data)

    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                safe_name(info.filename.rstrip("/"))
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise PublicSourceError("archive-symlink")
                total += info.file_size
                if total > 1024**3 or info.file_size > 256 * 1024**2:
                    raise PublicSourceError("archive-size-limit")
                if not info.is_dir():
                    member(info.filename, archive.read(info))
    elif tarfile.is_tarfile(path):
        with tarfile.open(path) as archive:
            for info in archive:
                safe_name(info.name.rstrip("/"))
                if not info.isfile() and not info.isdir():
                    raise PublicSourceError("archive-special-file")
                total += info.size
                if total > 1024**3 or info.size > 256 * 1024**2:
                    raise PublicSourceError("archive-size-limit")
                if info.isfile():
                    stream = archive.extractfile(info)
                    if stream is None:
                        raise PublicSourceError("archive-member-unreadable")
                    member(info.name, stream.read())
    else:
        raise PublicSourceError("unsupported-archive")
    check_names(hashes)
    return hashes


def main() -> int:
    """公開checkoutで引数のrootを検査し、検出値を出さず結果だけ返す。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", type=Path, default=Path(__file__).resolve().parents[1]
    )
    parser.add_argument(
        "--repository-url", help="公開先として設定済みのoriginだけを許可する"
    )
    parser.add_argument(
        "--archive",
        type=Path,
        action="append",
        default=[],
        help="ZIP/wheel/sdistのmemberも検査する",
    )
    args = parser.parse_args()
    try:
        check_tree(args.root.resolve(), repository_url=args.repository_url)
        for path in args.archive:
            scan_archive(path)
    except (PublicSourceError, OSError, ValueError, KeyError, TypeError) as exc:
        print(
            str(exc)
            if isinstance(exc, PublicSourceError)
            else "public-source-check-failed"
        )
        return 1
    print("公開用ファイルとGit metadataの検査: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

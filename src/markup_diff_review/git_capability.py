"""稼働PCのシステムGitが比較機能の前提を満たすか判定する。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import re
import subprocess
from typing import Literal

from markup_diff_review.localization import translate
from markup_diff_review.logging_config import get_logger
from markup_diff_review.subprocess_config import subprocess_creation_flags

GitCapabilityStatus = Literal["available", "missing", "unsupported", "unavailable"]
GitVersion = tuple[int, int, int]
MINIMUM_GIT_VERSION: GitVersion = (2, 30, 0)
MINIMUM_GIT_VERSION_TEXT = ".".join(str(part) for part in MINIMUM_GIT_VERSION)
GIT_VERSION_TIMEOUT_SECONDS = 5.0
GIT_VERSION_PATTERN = re.compile(
    r"^git version (?P<major>\d+)\.(?P<minor>\d+)(?:\.(?P<patch>\d+))?"
    r"(?P<suffix>[^\s]*)"
)
LOGGER = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class GitCapability:
    """システムGitの利用可否と利用者向け案内を保持する。"""

    status: GitCapabilityStatus
    version: GitVersion | None = None
    version_text: str | None = None

    @property
    def available(self) -> bool:
        """Git比較を利用できる場合にTrueを返す。"""
        return self.status == "available"

    @property
    def notice_message(self) -> str | None:
        """生成済みサイト専用画面へ表示するneutralな案内を返す。"""
        if self.status == "available":
            return None
        if self.status == "unsupported":
            detected = self.version_text or translate("不明")
            return translate(
                "Git %(detected)sが検出されましたが、Gitを使用する比較には%(MINIMUM_GIT_VERSION_TEXT)s以上が必要です。現在は生成済みサイトの比較のみ利用できます。Gitを更新し、アプリケーションを再起動してください。",
                detected=detected,
                MINIMUM_GIT_VERSION_TEXT=MINIMUM_GIT_VERSION_TEXT,
            )
        if self.status == "missing":
            return translate(
                "Git CLIが見つからないため、現在は生成済みサイトの比較のみ利用できます。Gitを使用する比較には、GitをインストールしてPATHを設定し、アプリケーションを再起動してください。"
            )
        return translate(
            "Git CLIのバージョンを確認できないため、現在は生成済みサイトの比較のみ利用できます。GitをPATHから実行できることを確認し、アプリケーションを再起動してください。"
        )

    @property
    def error_message(self) -> str | None:
        """Git比較を直接指定した要求へ返す操作可能なエラーを返す。"""
        notice = self.notice_message
        if notice is None:
            return None
        return translate("Gitを使用する比較を利用できません。%(notice)s", notice=notice)


GitVersionRunner = Callable[..., subprocess.CompletedProcess[bytes]]


def inspect_git_capability(*, runner: GitVersionRunner | None = None) -> GitCapability:
    """`git --version`を実行し、Git比較の利用可否を判定する。

    Args:
        runner: テストで差し替えるGitコマンド実行関数。

    Returns:
        同一プロセス内で再利用できるGit利用可否。
    """
    command_runner = runner or subprocess.run
    try:
        result = command_runner(
            ["git", "--version"],
            check=False,
            capture_output=True,
            timeout=GIT_VERSION_TIMEOUT_SECONDS,
            # Windows GUI exeの起動時Git確認でコンソールを生成しない。
            creationflags=subprocess_creation_flags(),
        )
    except FileNotFoundError:
        capability = GitCapability(status="missing")
    except OSError as exc:
        LOGGER.warning("Git capability check failed error_type=%s", type(exc).__name__)
        capability = GitCapability(status="unavailable")
    except subprocess.TimeoutExpired:
        LOGGER.warning(
            "Git capability check timed out timeout_seconds=%.1f",
            GIT_VERSION_TIMEOUT_SECONDS,
        )
        capability = GitCapability(status="unavailable")
    else:
        capability = _capability_from_result(result)

    if capability.available:
        LOGGER.info("Git capability available version=%s", capability.version_text)
    else:
        LOGGER.warning(
            "Git capability unavailable status=%s version=%s required=%s",
            capability.status,
            capability.version_text,
            MINIMUM_GIT_VERSION_TEXT,
        )
    return capability


def require_git_capability(capability: GitCapability) -> None:
    """利用不可なGit判定を操作可能なエラーへ変換する。

    Args:
        capability: 検証済みのGit利用可否。

    Raises:
        RuntimeError: Git比較の前提を満たさない場合。
    """
    if capability.available:
        return
    raise RuntimeError(
        capability.error_message or translate("Gitを使用する比較を利用できません。")
    )


def _capability_from_result(
    result: subprocess.CompletedProcess[bytes],
) -> GitCapability:
    """`git --version`の完了結果を利用可否へ変換する。

    Args:
        result: Gitコマンドの完了結果。

    Returns:
        終了コードと標準出力から判定したGit利用可否。
    """
    if result.returncode != 0:
        return GitCapability(status="unavailable")
    output = result.stdout.decode("utf-8", errors="replace").strip()
    match = GIT_VERSION_PATTERN.match(output)
    if match is None:
        return GitCapability(status="unavailable")
    patch = match.group("patch")
    version = (
        int(match.group("major")),
        int(match.group("minor")),
        int(patch) if patch is not None else 0,
    )
    version_text = output.removeprefix("git version ").strip()
    status: GitCapabilityStatus = (
        "available" if version >= MINIMUM_GIT_VERSION else "unsupported"
    )
    return GitCapability(status=status, version=version, version_text=version_text)

"""Git plumbing. Every git call goes through one lock to avoid index.lock races."""
from __future__ import annotations

import subprocess
import threading
from pathlib import Path

IDENT = ["-c", "user.name=agent-forge", "-c", "user.email=agent-forge@localhost"]


class GitError(RuntimeError):
    pass


class Git:
    def __init__(self, repo: Path):
        self.repo = repo
        self._lock = threading.Lock()

    def run(self, *args: str, cwd: Path | None = None, check: bool = True) -> str:
        with self._lock:
            p = subprocess.run(["git", *IDENT, *args], cwd=cwd or self.repo,
                               capture_output=True, text=True, check=False)
        if check and p.returncode != 0:
            raise GitError(f"git {' '.join(args)} failed: {p.stderr.strip() or p.stdout.strip()}")
        return p.stdout

    def ok(self, *args: str, cwd: Path | None = None) -> bool:
        try:
            self.run(*args, cwd=cwd)
            return True
        except GitError:
            return False

    def head(self, cwd: Path | None = None) -> str:
        return self.run("rev-parse", "HEAD", cwd=cwd).strip()

    def add_worktree(self, path: Path, branch: str, base: str) -> None:
        self.run("worktree", "add", "-b", branch, str(path), base)

    def remove_worktree(self, path: Path, branch: str | None = None) -> None:
        self.run("worktree", "remove", "--force", str(path), check=False)
        if branch:
            self.run("branch", "-D", branch, check=False)

    def commit_all(self, cwd: Path, message: str) -> bool:
        """Commit everything. Returns False when there is nothing to commit."""
        self.run("add", "-A", cwd=cwd)
        if not self.run("status", "--porcelain", cwd=cwd).strip():
            return False
        self.run("commit", "-q", "-m", message, cwd=cwd)
        return True

    def changed_files(self, cwd: Path, base: str) -> list[str]:
        return [f for f in self.run("diff", "--name-only", f"{base}..HEAD", cwd=cwd).splitlines() if f]

    def diff(self, cwd: Path, base: str, unified: int = 3) -> str:
        return self.run("diff", f"-U{unified}", f"{base}..HEAD", cwd=cwd)

    def status(self, cwd: Path) -> str:
        return self.run("status", "--porcelain", cwd=cwd)

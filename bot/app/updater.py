"""GitHub 遠端檢查與一鍵安全熱更新模組（透過 Telegram /update 觸發）。"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import py_compile
import shutil
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

GITHUB_API_BASE = "https://api.github.com"


@dataclass(frozen=True)
class UpdateCheckResult:
    repo: str
    branch: str
    current_sha: str
    latest_sha: str
    commit_message: str
    commit_date: str
    has_update: bool


@dataclass(frozen=True)
class UpdateApplyResult:
    new_sha: str
    updated_files: list[str]
    requirements_changed: bool


class GitHubUpdater:
    """從 GitHub 檢查最新版本並以語法預檢機制安全套用 Bot 程式碼更新。"""

    def __init__(
        self,
        *,
        repo: str,
        branch: str = "main",
        token: str = "",
        app_dir: Path | None = None,
        state_file: Path | None = None,
        requirements_file: Path | None = None,
    ) -> None:
        self.repo = repo.strip()
        self.branch = branch.strip() or "main"
        self.token = token.strip()
        self.app_dir = app_dir or Path(__file__).resolve().parent
        self.state_file = state_file or Path("/app/data/update_state.json")
        self.requirements_file = requirements_file or (self.app_dir.parent / "requirements.txt")

    @property
    def enabled(self) -> bool:
        return "/" in self.repo

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "tapo-pet-monitor-bot",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def read_state(self) -> dict[str, Any]:
        if not self.state_file.exists():
            return {}
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def write_state(self, state: dict[str, Any]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def consume_just_updated_notice(self) -> str | None:
        """若剛完成重啟更新，回傳版本短碼並清除標記（供開機自動通知 Telegram）。"""
        state = self.read_state()
        if not state.get("just_updated"):
            return None
        sha = str(state.get("current_sha", ""))[:7]
        state["just_updated"] = False
        self.write_state(state)
        return sha or "latest"

    async def check_update(self) -> UpdateCheckResult:
        if not self.enabled:
            raise ValueError("尚未設定 GITHUB_REPO（格式：owner/repo）。")

        import httpx

        url = f"{GITHUB_API_BASE}/repos/{self.repo}/commits/{self.branch}"
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=self._headers())
            if resp.status_code == 404:
                raise RuntimeError(
                    f"找不到儲存庫 {self.repo}（若為私人儲存庫，請設定唯讀 GITHUB_TOKEN）"
                )
            resp.raise_for_status()
            data = resp.json()

        latest_sha = str(data["sha"])
        commit_info = data.get("commit", {})
        message = str(commit_info.get("message", "")).splitlines()[0].strip()
        commit_date = str(commit_info.get("committer", {}).get("date", ""))

        state = self.read_state()
        current_sha = str(state.get("current_sha", ""))
        has_update = (current_sha != latest_sha)

        return UpdateCheckResult(
            repo=self.repo,
            branch=self.branch,
            current_sha=current_sha,
            latest_sha=latest_sha,
            commit_message=message,
            commit_date=commit_date,
            has_update=has_update,
        )

    async def download_and_apply_update(self, target_sha: str | None = None) -> UpdateApplyResult:
        if not self.enabled:
            raise ValueError("尚未設定 GITHUB_REPO。")

        import httpx

        ref = target_sha or self.branch
        tarball_url = f"{GITHUB_API_BASE}/repos/{self.repo}/tarball/{ref}"
        async with httpx.AsyncClient(timeout=45.0, follow_redirects=True) as client:
            resp = await client.get(tarball_url, headers=self._headers())
            if resp.status_code == 404:
                raise RuntimeError(
                    f"無法下載 {self.repo} 更新檔（若為私人儲存庫，請於 .env 或 Telegram 設定 GITHUB_TOKEN）"
                )
            resp.raise_for_status()
            tar_bytes = resp.content

        resolved_sha = target_sha or self.branch
        return self.apply_tarball_bytes(tar_bytes, new_sha=resolved_sha)

    def apply_tarball_bytes(self, tar_bytes: bytes, *, new_sha: str) -> UpdateApplyResult:
        """解壓 GitHub tarball、預先編譯驗證每個 .py 檔，全數通過後才套用覆寫。"""
        current_req_hash = (
            hashlib.sha256(self.requirements_file.read_bytes()).hexdigest()
            if self.requirements_file.exists()
            else ""
        )
        new_req_bytes: bytes | None = None

        with tempfile.TemporaryDirectory(prefix="pet_bot_update_") as tmp_dir_str:
            staging_app = Path(tmp_dir_str) / "app"
            staging_app.mkdir(parents=True, exist_ok=True)
            staged_files: list[Path] = []

            with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
                for member in tf.getmembers():
                    if not member.isfile():
                        continue
                    parts = Path(member.name).parts
                    # GitHub tarball 根目錄通常為 <owner>-<repo>-<sha>/...
                    if len(parts) < 3:
                        continue
                    rel_parts = parts[1:]

                    if rel_parts == ("bot", "requirements.txt"):
                        extracted = tf.extractfile(member)
                        if extracted is not None:
                            new_req_bytes = extracted.read()
                        continue

                    if len(rel_parts) >= 3 and rel_parts[0] == "bot" and rel_parts[1] == "app":
                        sub_rel = Path(*rel_parts[2:])
                        if sub_rel.suffix != ".py":
                            continue
                        extracted = tf.extractfile(member)
                        if extracted is None:
                            continue
                        dest = staging_app / sub_rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(extracted.read())
                        staged_files.append(dest)

            if not staged_files:
                raise RuntimeError("更新封包中找不到 bot/app/*.py 檔案，已中止更新。")

            # 套用前逐一做 Python 語法編譯驗證，避免有問題的程式弄壞機器人
            for py_file in staged_files:
                py_compile.compile(str(py_file), doraise=True)

            updated_names: list[str] = []
            for py_file in staged_files:
                rel = py_file.relative_to(staging_app)
                target = self.app_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(py_file, target)
                updated_names.append(str(rel).replace("\\", "/"))

        requirements_changed = False
        if new_req_bytes is not None:
            new_req_hash = hashlib.sha256(new_req_bytes).hexdigest()
            requirements_changed = bool(current_req_hash and new_req_hash != current_req_hash)

        self.write_state(
            {
                "current_sha": new_sha,
                "just_updated": True,
                "updated_files": sorted(updated_names),
            }
        )
        return UpdateApplyResult(
            new_sha=new_sha,
            updated_files=sorted(updated_names),
            requirements_changed=requirements_changed,
        )

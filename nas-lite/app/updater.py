"""nas-lite GitHub 線上安全熱更新模組（透過 Telegram /update 直接更新 TS-131P 上的程式）。"""

from __future__ import annotations

import io
import json
import os
import py_compile
import re
import shutil
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

GITHUB_API_BASE = "https://api.github.com"
GITHUB_WEB_BASE = "https://github.com"
GITHUB_CODELOAD_BASE = "https://codeload.github.com"


@dataclass(frozen=True)
class LiteUpdateCheck:
    repo: str
    branch: str
    current_sha: str
    latest_sha: str
    commit_message: str
    has_update: bool


@dataclass(frozen=True)
class LiteUpdateApply:
    new_sha: str
    updated_files: list[str]


class LiteGitHubUpdater:
    def __init__(
        self,
        *,
        repo: str,
        branch: str = "main",
        token: str = "",
        app_dir: Path | None = None,
        state_file: Path | None = None,
    ) -> None:
        self.repo = repo.strip()
        self.branch = branch.strip() or "main"
        self.token = token.strip()
        self.app_dir = app_dir or Path(__file__).resolve().parent
        self.state_file = state_file or (self.app_dir.parent / "data" / "update_state.json")

    def _headers(self) -> dict[str, str]:
        h = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "tapo-pet-monitor-nas-lite",
        }
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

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
        state = self.read_state()
        if not state.get("just_updated"):
            return None
        sha = str(state.get("current_sha", ""))[:7]
        state["just_updated"] = False
        self.write_state(state)
        return sha or "latest"

    @staticmethod
    def _parse_commits_atom(xml_text: str) -> tuple[str, str]:
        """解析 GitHub commits Atom feed（免 API 限流），回傳 (latest_sha, commit_message)。"""
        root = ET.fromstring(xml_text)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        entry = root.find("a:entry", ns) or root.find("entry")
        if entry is None:
            raise RuntimeError("GitHub Atom feed 內找不到最新提交紀錄。")
        id_el = entry.find("a:id", ns)
        if id_el is None:
            id_el = entry.find("id")
        title_el = entry.find("a:title", ns)
        if title_el is None:
            title_el = entry.find("title")
        raw_id = (id_el.text or "").strip() if id_el is not None else ""
        m = re.search(r"([0-9a-fA-F]{40})", raw_id)
        if not m:
            raise RuntimeError("無法從 GitHub Atom feed 解析 commit SHA。")
        sha = m.group(1).lower()
        msg = " ".join(((title_el.text or "") if title_el is not None else "").split()).strip()
        return sha, msg

    async def _check_via_atom(self) -> tuple[str, str]:
        import httpx

        url = f"{GITHUB_WEB_BASE}/{self.repo}/commits/{self.branch}.atom"
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(url, headers={"User-Agent": "tapo-pet-monitor-nas-lite"})
            if resp.status_code == 404:
                raise RuntimeError(f"找不到 {self.repo}（Private 儲存庫請填入唯讀 GITHUB_TOKEN）")
            resp.raise_for_status()
            return self._parse_commits_atom(resp.text)

    async def _check_via_api(self) -> tuple[str, str]:
        import httpx

        url = f"{GITHUB_API_BASE}/repos/{self.repo}/commits/{self.branch}"
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=self._headers())
            if resp.status_code == 404:
                raise RuntimeError(f"找不到 {self.repo}（Private 儲存庫請填入唯讀 GITHUB_TOKEN）")
            resp.raise_for_status()
            data = resp.json()
        latest_sha = str(data["sha"])
        msg = str(data.get("commit", {}).get("message", "")).splitlines()[0].strip()
        return latest_sha, msg

    async def check_update(self) -> LiteUpdateCheck:
        # 公開儲存庫無 Token 時優先走 Atom feed（完全不受 GitHub API 60次/小時限流影響）
        methods = (
            (self._check_via_api, self._check_via_atom)
            if self.token
            else (self._check_via_atom, self._check_via_api)
        )
        last_exc: Exception | None = None
        latest_sha = ""
        msg = ""
        for fn in methods:
            try:
                latest_sha, msg = await fn()
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc

        current_sha = str(self.read_state().get("current_sha", ""))
        return LiteUpdateCheck(
            repo=self.repo,
            branch=self.branch,
            current_sha=current_sha,
            latest_sha=latest_sha,
            commit_message=msg,
            has_update=(current_sha != latest_sha),
        )

    async def download_and_apply(self, target_sha: str | None = None) -> LiteUpdateApply:
        import httpx

        ref = target_sha or self.branch
        codeload_url = f"{GITHUB_CODELOAD_BASE}/{self.repo}/tar.gz/{ref}"
        api_url = f"{GITHUB_API_BASE}/repos/{self.repo}/tarball/{ref}"
        urls = (api_url, codeload_url) if self.token else (codeload_url, api_url)

        tar_bytes: bytes | None = None
        last_exc: Exception | None = None
        async with httpx.AsyncClient(timeout=45.0, follow_redirects=True) as client:
            for url in urls:
                try:
                    headers = (
                        self._headers()
                        if url.startswith(GITHUB_API_BASE)
                        else {"User-Agent": "tapo-pet-monitor-nas-lite"}
                    )
                    resp = await client.get(url, headers=headers)
                    if resp.status_code == 404:
                        raise RuntimeError("下載更新檔失敗（Private 儲存庫請填入 GITHUB_TOKEN）")
                    resp.raise_for_status()
                    tar_bytes = resp.content
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
        if tar_bytes is None:
            raise last_exc or RuntimeError("下載更新包失敗")
        return self.apply_tarball_bytes(tar_bytes, new_sha=ref)

    def apply_tarball_bytes(self, tar_bytes: bytes, *, new_sha: str) -> LiteUpdateApply:
        with tempfile.TemporaryDirectory(prefix="nas_lite_upd_") as tmp_str:
            staging = Path(tmp_str) / "app"
            staging.mkdir(parents=True, exist_ok=True)
            staged: list[Path] = []

            with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
                for member in tf.getmembers():
                    if not member.isfile():
                        continue
                    parts = Path(member.name).parts
                    if len(parts) < 4:
                        continue
                    rel_parts = parts[1:]
                    if rel_parts[0] == "nas-lite" and rel_parts[1] == "app":
                        sub_rel = Path(*rel_parts[2:])
                        if sub_rel.suffix != ".py":
                            continue
                        f = tf.extractfile(member)
                        if f is None:
                            continue
                        dest = staging / sub_rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(f.read())
                        staged.append(dest)

            if not staged:
                raise RuntimeError("更新包內找不到 nas-lite/app/*.py 檔案。")

            for py_file in staged:
                py_compile.compile(str(py_file), doraise=True)

            updated: list[str] = []
            for py_file in staged:
                rel = py_file.relative_to(staging)
                target = self.app_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(py_file, target)
                updated.append(str(rel).replace("\\", "/"))

        self.write_state(
            {
                "current_sha": new_sha,
                "just_updated": True,
                "updated_files": sorted(updated),
            }
        )
        return LiteUpdateApply(new_sha=new_sha, updated_files=sorted(updated))

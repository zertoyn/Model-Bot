from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar

import httpx
import psutil

from app.busting.config import BustingConfig, BustingProfile, decode_busting_config

logger = logging.getLogger(__name__)
T = TypeVar("T")


class BustingManager:
    def __init__(self, control_db, project_root: Path) -> None:
        self.control_db = control_db
        self.project_root = project_root.resolve()
        self._lock = asyncio.Lock()
        self._config = BustingConfig()
        self._process: subprocess.Popen | None = None
        self._active_profile: BustingProfile | None = None
        self._switching = False
        self._last_error = ""
        self._last_transition = int(time.time())
        self._cleanup_task: asyncio.Task | None = None
        self.reload()

    def reload(self) -> None:
        row = self.control_db.execute(
            "SELECT config_json FROM busting_config WHERE id=1"
        ).fetchone()
        try:
            self._config = decode_busting_config(row["config_json"] if row else None)
            self._last_error = ""
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self._config = BustingConfig()
            self._last_error = f"Invalid saved configuration: {type(exc).__name__}"
            logger.error("Busting configuration could not be loaded: %s", type(exc).__name__)

    def save(self, value: BustingConfig) -> None:
        self.control_db.execute(
            """INSERT INTO busting_config(id,config_json,updated_at)
            VALUES(1,?,CURRENT_TIMESTAMP) ON CONFLICT(id) DO UPDATE SET
            config_json=excluded.config_json,updated_at=CURRENT_TIMESTAMP""",
            (value.model_dump_json(),),
        )
        self.control_db.commit()
        self._config = value
        self._last_error = ""

    async def configure(self, value: BustingConfig) -> None:
        self.save(value)
        if self._active_profile is not None and not self._active_profile_is_configured():
            if self._cleanup_task is None or self._cleanup_task.done():
                self._cleanup_task = asyncio.create_task(self._stop_if_stale())
                self._cleanup_task.add_done_callback(self._cleanup_completed)

    def _cleanup_completed(self, task: asyncio.Task) -> None:
        try:
            error = task.exception()
        except asyncio.CancelledError:
            return
        if error is not None:
            self._last_error = f"Model cleanup failed: {type(error).__name__}"
            logger.error("Busting model cleanup failed: %s", type(error).__name__)

    def _active_profile_is_configured(self) -> bool:
        if not self._config.enabled or self._active_profile is None:
            return False
        return any(
            profile.id == self._active_profile.id
            and profile.model_dump() == self._active_profile.model_dump()
            and profile.enabled
            and bool(profile.start_script.strip())
            for profile in self._config.profiles
        )

    async def _stop_if_stale(self) -> None:
        async with self._lock:
            if self._active_profile is not None and not self._active_profile_is_configured():
                await self._stop_active()

    def public_config(self) -> dict[str, Any]:
        return self._config.model_dump()

    def status(self, buffered_jobs: int = 0) -> dict[str, Any]:
        process_running = bool(self._process and self._process.poll() is None)
        return {
            "enabled": self._config.enabled,
            "active_profile": self._active_profile.id if self._active_profile else "",
            "active_name": self._active_profile.name if self._active_profile else "",
            "process_running": process_running,
            "switching": self._switching,
            "buffered_jobs": max(0, int(buffered_jobs)),
            "last_error": self._last_error,
            "updated_at": self._last_transition,
            "profiles": [
                {
                    "id": profile.id,
                    "name": profile.name,
                    "enabled": profile.enabled,
                    "modules": list(profile.modules),
                    "script_configured": bool(profile.start_script.strip()),
                }
                for profile in self._config.profiles
            ],
        }

    def profile_for(self, module: str) -> BustingProfile | None:
        if not self._config.enabled:
            return None
        return next(
            (
                profile for profile in self._config.profiles
                if profile.enabled
                and profile.start_script.strip()
                and module in profile.modules
            ),
            None,
        )

    async def run_for(
        self,
        module: str,
        operation: Callable[[BustingProfile | None], Awaitable[T]],
    ) -> T:
        has_managed_profiles = self._config.enabled and any(
            profile.enabled and profile.start_script.strip()
            for profile in self._config.profiles
        )
        if not has_managed_profiles and self._active_profile is None:
            return await operation(None)
        async with self._lock:
            profile = self.profile_for(module)
            if profile is None:
                await self._stop_active()
                return await operation(None)
            await self._ensure_active(profile)
            return await operation(profile)

    def _script_command(self, script_value: str) -> tuple[list[str], Path]:
        script = Path(os.path.expandvars(os.path.expanduser(script_value)))
        if not script.is_absolute():
            script = self.project_root / script
        script = script.resolve()
        if not script.is_file():
            raise RuntimeError("Configured model script does not exist")
        suffix = script.suffix.casefold()
        if suffix in {".bat", ".cmd"}:
            if os.name != "nt":
                raise RuntimeError("Windows batch scripts can only run on Windows")
            return ["cmd.exe", "/d", "/c", str(script)], script.parent
        if suffix == ".ps1":
            if os.name != "nt":
                raise RuntimeError("PowerShell scripts can only run on Windows")
            return [
                "powershell.exe", "-NoProfile", "-NonInteractive",
                "-File", str(script),
            ], script.parent
        if suffix == ".sh":
            return ["bash", str(script)], script.parent
        if suffix == ".py":
            return [sys.executable, str(script)], script.parent
        return [str(script)], script.parent

    async def _ensure_active(self, profile: BustingProfile) -> None:
        if self._active_profile and self._same_profile(self._active_profile, profile):
            if self._process and self._process.poll() is None:
                return
            raise RuntimeError("Active model process exited unexpectedly")
        self._switching = True
        self._last_error = ""
        try:
            await self._stop_active()
            self._switching = True
            command, working_directory = self._script_command(profile.start_script)
            creation_flags = (
                subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            )
            popen_options: dict[str, Any] = {}
            if os.name != "nt":
                popen_options["start_new_session"] = True
            child_env = os.environ.copy()
            if profile.python_executable:
                child_env["PYTHON"] = profile.python_executable
            if profile.venv_dir:
                child_env["VENV_DIR"] = profile.venv_dir
            self._process = subprocess.Popen(
                command,
                cwd=working_directory,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creation_flags,
                env=child_env,
                **popen_options,
            )
            self._active_profile = profile
            await self._wait_ready(profile)
            self._last_transition = int(time.time())
            logger.info("Busting model profile ready id=%s", profile.id)
        except Exception as exc:
            self._last_error = f"Profile activation failed: {type(exc).__name__}"
            await self._terminate_process()
            self._active_profile = None
            logger.error(
                "Busting model activation failed profile=%s error=%s",
                profile.id,
                type(exc).__name__,
            )
            raise RuntimeError("Could not activate the configured model profile") from exc
        finally:
            self._switching = False

    async def _wait_ready(self, profile: BustingProfile) -> None:
        deadline = time.monotonic() + profile.startup_timeout_sec
        if not profile.health_url:
            await asyncio.sleep(min(2, profile.startup_timeout_sec))
            if self._process is None or self._process.poll() is not None:
                raise RuntimeError("Model start script exited before becoming ready")
            return
        async with httpx.AsyncClient(timeout=2) as client:
            while time.monotonic() < deadline:
                if self._process is None or self._process.poll() is not None:
                    raise RuntimeError("Model start script exited before becoming ready")
                try:
                    response = await client.get(profile.health_url)
                    if response.is_success:
                        return
                except httpx.HTTPError as exc:
                    logger.debug(
                        "Busting readiness check pending profile=%s error=%s",
                        profile.id,
                        type(exc).__name__,
                    )
                await asyncio.sleep(0.5)
        raise TimeoutError("Model health check timed out")

    async def _stop_active(self) -> None:
        profile = self._active_profile
        if profile is None and self._process is None:
            return
        self._switching = True
        try:
            if profile and profile.stop_script.strip():
                stop_process = None
                try:
                    command, working_directory = self._script_command(profile.stop_script)
                    stop_process = await asyncio.create_subprocess_exec(
                        *command,
                        cwd=working_directory,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        **(
                            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                            if os.name == "nt" else {"start_new_session": True}
                        ),
                    )
                    await asyncio.wait_for(
                        stop_process.wait(), timeout=profile.shutdown_timeout_sec
                    )
                except (OSError, RuntimeError, asyncio.TimeoutError) as exc:
                    if stop_process is not None and stop_process.returncode is None:
                        await asyncio.to_thread(
                            self._terminate_pid_tree, stop_process.pid
                        )
                        await stop_process.wait()
                    logger.warning(
                        "Busting stop script did not complete profile=%s error=%s",
                        profile.id,
                        type(exc).__name__,
                    )
            await asyncio.to_thread(self._terminate_process_tree)
            self._process = None
            self._active_profile = None
            self._last_transition = int(time.time())
        finally:
            self._switching = False

    def _terminate_process_tree(self) -> None:
        process = self._process
        if process is None or process.poll() is not None:
            return
        self._terminate_pid_tree(process.pid)
        process.poll()

    @staticmethod
    def _terminate_pid_tree(pid: int) -> None:
        try:
            root = psutil.Process(pid)
            children = root.children(recursive=True)
        except psutil.NoSuchProcess:
            return
        except psutil.AccessDenied as exc:
            raise RuntimeError("Cannot verify ownership of managed model process") from exc
        for child in reversed(children):
            try:
                child.terminate()
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied as exc:
                raise RuntimeError("Cannot stop a managed model child process") from exc
        try:
            root.terminate()
        except psutil.NoSuchProcess:
            process.poll()
            return
        except psutil.AccessDenied as exc:
            raise RuntimeError("Cannot stop the managed model process") from exc
        _, alive = psutil.wait_procs([*children, root], timeout=3)
        for survivor in alive:
            try:
                survivor.kill()
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied as exc:
                raise RuntimeError("Cannot terminate a remaining model process") from exc

    async def _terminate_process(self) -> None:
        await asyncio.to_thread(self._terminate_process_tree)
        self._process = None

    @staticmethod
    def _same_profile(left: BustingProfile, right: BustingProfile) -> bool:
        return left.model_dump() == right.model_dump()

    async def close(self) -> None:
        if self._cleanup_task and not self._cleanup_task.done():
            await self._cleanup_task
        async with self._lock:
            await self._stop_active()

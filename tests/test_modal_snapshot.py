"""Offline checks of the /app snapshot hand-off with a fake Modal sandbox."""
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from harbor.environments.base import ExecResult
from harbor.environments.modal import ModalEnvironment

from px_eval import modal_snapshot as snap

# The staging command runs in a Linux sandbox; run it for real only where the same tools exist.
REAL_SHELL = sys.platform != "win32" and shutil.which("bash") is not None


def environment(return_code: int = 0) -> snap.SnapshotModalEnvironment:
    env = snap.SnapshotModalEnvironment.__new__(snap.SnapshotModalEnvironment)
    env._sandbox = MagicMock()
    env._sandbox.snapshot_directory.aio = AsyncMock(return_value=MagicMock(object_id="im-123"))
    env._sandbox.mount_image.aio = AsyncMock()
    env.logger = MagicMock()
    env.exec = AsyncMock(return_value=ExecResult(return_code=return_code, stdout="", stderr="tar failed"))
    return env


class SnapshotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.target = Path(self.tmp.name) / "artifacts/app"

    async def test_app_download_writes_only_the_snapshot_id(self):
        env = environment()
        await env.download_dir_with_exclusions(source_dir="/app/", target_dir=self.target, exclude=["**/x y/**"])
        command = env.exec.await_args.args[0]
        self.assertIn("--exclude='**/x y/**' -C /app .", command)
        self.assertIn(f"tar -xf - -C {snap.STAGE}", command)
        env._sandbox.snapshot_directory.aio.assert_awaited_once_with(
            snap.STAGE, timeout=snap.SNAPSHOT_TIMEOUT_SEC, ttl=None)
        self.assertEqual([path.name for path in self.target.iterdir()], [snap.MARKER])
        self.assertEqual(json.loads((self.target / snap.MARKER).read_text())["image_id"], "im-123")

    async def test_failed_stage_raises_before_any_snapshot(self):
        env = environment(return_code=2)
        with self.assertRaisesRegex(RuntimeError, "tar failed"):
            await env.download_dir("/app", self.target)
        env._sandbox.snapshot_directory.aio.assert_not_awaited()

    @unittest.skipUnless(REAL_SHELL, "needs bash and GNU tar")
    async def test_symlinks_out_of_app_are_dropped(self):
        for name, target in [("absolute", "/etc/passwd"), ("relative", "../../outside"),
                             ("through a link", "../up/etc"), ("absolute into the stage", "stage"),
                             ("named after the stage", "../../stage/solve.py"), ("a loop", "link")]:
            with self.subTest(name), TemporaryDirectory() as root:
                if name == "absolute into the stage":
                    target = f"{root}/stage/solve.py"
                env = self.local_environment(root, {"solve.py": None, "sub/link": target, "up": ".."})
                await env.download_dir(str(snap.SOURCE), self.target)
                stage = Path(root) / "stage"
                self.assertFalse(os.path.lexists(stage / "sub/link"))
                self.assertTrue((stage / "solve.py").is_file())
                env._sandbox.snapshot_directory.aio.assert_awaited_once()
                self.assertIn(f"dropping symlink that points outside the snapshot: ./sub/link -> {target}",
                              env.logger.warning.call_args.args[0])

    @unittest.skipUnless(REAL_SHELL, "needs bash and GNU tar")
    async def test_symlinks_inside_app_are_kept(self):
        with TemporaryDirectory() as root:
            env = self.local_environment(
                root, {"solve.py": None, "sub/link": "../solve.py", "self": ".", "dangling": "sub/missing",
                       "chain": "self/sub/link"})
            await env.download_dir(str(snap.SOURCE), self.target)
            self.assertEqual(os.readlink(Path(root) / "stage/sub/link"), "../solve.py")
            self.assertEqual(os.readlink(Path(root) / "stage/dangling"), "sub/missing")
            self.assertEqual(os.readlink(Path(root) / "stage/chain"), "self/sub/link")
            env._sandbox.snapshot_directory.aio.assert_awaited_once()
            env.logger.warning.assert_not_called()

    @unittest.skipUnless(REAL_SHELL, "needs bash and GNU tar")
    async def test_excluded_symlinks_do_not_matter(self):
        with TemporaryDirectory() as root:
            env = self.local_environment(root, {"solve.py": None, "venv/bin/python": "/usr/bin/python3"})
            await env.download_dir_with_exclusions(source_dir=str(snap.SOURCE), target_dir=self.target, exclude=["venv"])
            self.assertFalse((Path(root) / "stage/venv").exists())
            self.assertTrue((Path(root) / "stage/solve.py").is_file())
            env._sandbox.snapshot_directory.aio.assert_awaited_once()
            env.logger.warning.assert_not_called()

    @unittest.skipUnless(REAL_SHELL, "needs bash and GNU tar")
    async def test_unreadable_symlink_fails_the_snapshot(self):
        with TemporaryDirectory() as root:
            fake = Path(root) / "bin"
            fake.mkdir()
            (fake / "readlink").write_text("#!/bin/sh\nexit 1\n")
            (fake / "readlink").chmod(0o755)
            env = self.local_environment(root, {"solve.py": None, "link": "solve.py"},
                                         path=f"{fake}:{os.environ['PATH']}")
            with self.assertRaisesRegex(RuntimeError, r"could not stage"):
                await env.download_dir(str(snap.SOURCE), self.target)
            env._sandbox.snapshot_directory.aio.assert_not_awaited()

    def local_environment(self, root: str, files: dict[str, str | None],
                          path: str | None = None) -> snap.SnapshotModalEnvironment:
        """Run the real staging command on this computer, with /app and the stage under `root`."""
        source, stage = Path(root) / "app", Path(root) / "stage"
        for name, link in files.items():
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            if link is None:
                (source / name).write_text("x")
            else:
                (source / name).symlink_to(link)

        async def run(command, **_):
            done = subprocess.run(["bash", "-c", command], capture_output=True, text=True,
                                  env={**os.environ, "PATH": path or os.environ["PATH"]})
            return ExecResult(return_code=done.returncode, stdout=done.stdout, stderr=done.stderr)

        env = environment()
        env.exec = AsyncMock(side_effect=run)
        self.enterContext(patch.object(snap, "SOURCE", PurePosixPath(source.as_posix())))
        self.enterContext(patch.object(snap, "STAGE", stage.as_posix()))
        return env

    async def test_other_directories_use_harbor(self):
        env = environment()
        with patch.object(ModalEnvironment, "download_dir", new_callable=AsyncMock) as download, \
                patch.object(ModalEnvironment, "upload_dir", new_callable=AsyncMock) as upload:
            await env.download_dir("/logs/agent", self.target)
            await env.upload_dir(self.target, "/app")
        download.assert_awaited_once_with("/logs/agent", self.target)
        upload.assert_awaited_once_with(self.target, "/app")
        env._sandbox.snapshot_directory.aio.assert_not_awaited()
        env._sandbox.mount_image.aio.assert_not_awaited()

    async def test_upload_with_a_snapshot_id_mounts_it(self):
        self.target.mkdir(parents=True)
        (self.target / snap.MARKER).write_text(json.dumps({"image_id": "im-123"}))
        env = environment()
        with patch.object(snap.modal.Image, "from_id", return_value="image") as from_id:
            await env.upload_dir(self.target, "/app")
        from_id.assert_called_once_with("im-123")
        env._sandbox.mount_image.aio.assert_awaited_once_with("/app", "image")
        env.exec.assert_awaited_once_with("chmod a+rwx /app", user="root")


if __name__ == "__main__":
    unittest.main()

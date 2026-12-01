"""A Modal environment that moves the /app artifact between sandboxes as a Modal snapshot.

Harbor normally downloads a directory artifact from the agent sandbox to this computer and uploads it
into the verifier sandbox. For /app, this environment keeps the bytes on Modal:

- Agent sandbox: copy /app with the artifact's tar excludes to a stage directory, snapshot the stage, and
  write only the snapshot's Image ID into the host artifact directory.
- Verifier sandbox: when the host artifact directory has an Image ID, mount that Image at /app.

The Image ID file is a normal artifact, so a regrade job copies it and mounts the same snapshot.
Use it with `import_path: px_eval.modal_snapshot:SnapshotModalEnvironment` in the EnvironmentConfig.
"""

import json
import shlex
from pathlib import Path, PurePosixPath

import modal
from harbor.environments.modal import ModalEnvironment

SOURCE = PurePosixPath("/app")
STAGE = "/tmp/px-snapshot"
MARKER = ".px-modal-snapshot.json"
SNAPSHOT_TIMEOUT_SEC = 600
# Run in the stage. Harbor's own Modal download of /app (tar_transfer.extract_dir, tarfile filter="data")
# skips each symlink that is absolute or resolves outside /app. Drop those links here too, plus any link
# that gets out only through one of them (Harbor would keep that one, dangling), so the verifier never
# follows a link out of /app. Every link is judged before any is removed, so the order does not matter.
DROP_ESCAPING_LINKS = r"""
# Succeed if path $1 leaves the stage when the stage is mounted at /app, as in the verifier. The walk
# reads links from the stage (what the verifier mounts; the live /app still has the excluded paths) and
# treats its root as the top, so any `..` above it counts as leaving, even ../px-snapshot/x or ../app/x.
escapes() {
  local cur= todo=$1 part next target hops=0
  while [ -n "$todo" ]; do
    part=${todo%%/*}
    if [ "$part" = "$todo" ]; then todo=; else todo=${todo#*/}; fi
    case $part in
      ''|.) ;;
      ..) [ -n "$cur" ] || return 0; cur=${cur%/*} ;;
      *) next=$cur/$part
         if [ -L ".$next" ]; then
           hops=$((hops + 1)); [ $hops -le 40 ] || return 0  # a link loop: drop it, like the kernel's ELOOP
           target=$(readlink -- ".$next") || exit 1
           case $target in /*) return 0 ;; esac
           todo=$target${todo:+/$todo}
         else
           cur=$next
         fi ;;
    esac
  done
  return 1
}
find . -type l -print0 | {
  drop=()
  while IFS= read -r -d '' link; do
    if escapes "${link#./}"; then drop+=("$link"); fi
  done
  for link in "${drop[@]}"; do
    echo "dropping symlink that points outside the snapshot: $link -> $(readlink -- "$link")" >&2
    rm -f -- "$link" || exit 1
  done
}
"""


class SnapshotModalEnvironment(ModalEnvironment):
    async def download_dir(self, source_dir: str, target_dir: Path | str):
        if PurePosixPath(source_dir) != SOURCE:
            return await super().download_dir(source_dir, target_dir)
        await self._snapshot(target_dir, exclude=[])

    async def download_dir_with_exclusions(self, *, source_dir: str, target_dir: Path | str, exclude: list[str]):
        if PurePosixPath(source_dir) != SOURCE:
            return await super().download_dir_with_exclusions(
                source_dir=source_dir, target_dir=target_dir, exclude=exclude)
        await self._snapshot(target_dir, exclude=exclude)

    async def upload_dir(self, source_dir: Path | str, target_dir: str):
        marker = Path(source_dir) / MARKER
        if not marker.is_file():
            return await super().upload_dir(source_dir, target_dir)
        image = modal.Image.from_id(json.loads(marker.read_text())["image_id"])
        await self._sandbox.mount_image.aio(target_dir, image)
        # Modal mounts the directory root as root:root 0755; the verifier user may need to write there.
        await self.exec(f"chmod a+rwx {shlex.quote(target_dir)}", user="root")

    async def _snapshot(self, target_dir: Path | str, *, exclude: list[str]) -> None:
        # The same tar excludes as Harbor's download, so the verifier sees the same files.
        flags = " ".join(f"--exclude={shlex.quote(pattern)}" for pattern in exclude)
        result = await self.exec(
            f"set -o pipefail; rm -rf {STAGE} && mkdir -p {STAGE} && tar -cf - {flags} -C {SOURCE} . | tar -xf - -C {STAGE}"
            f" && cd {STAGE} || exit\n{DROP_ESCAPING_LINKS}",
            user="root", timeout_sec=SNAPSHOT_TIMEOUT_SEC,
        )
        if result.return_code != 0:
            raise RuntimeError(f"could not stage {SOURCE} for a snapshot: {result.stderr or result.stdout}")
        if result.stderr:
            self.logger.warning(result.stderr.strip())
        image = await self._sandbox.snapshot_directory.aio(STAGE, timeout=SNAPSHOT_TIMEOUT_SEC, ttl=None)
        Path(target_dir).mkdir(parents=True, exist_ok=True)
        (Path(target_dir) / MARKER).write_text(json.dumps({"image_id": image.object_id, "source": str(SOURCE)}))

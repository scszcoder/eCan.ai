"""browser-use 0.x writes its agent's files in the system's encoding, which on a Chinese Windows (GBK) fails on
emoji. This makes it UTF-8. Installed where a 0.x agent is about to be made, so that starting eCan does not load
browser-use."""
import asyncio
from pathlib import Path


def install() -> None:
    from browser_use.filesystem.file_system import BaseFile

    def write(self, path: Path) -> None:
        (path / self.full_name).write_text(self.content, encoding="utf-8")

    async def write_async(self, path: Path) -> None:
        await asyncio.to_thread(write, self, path)

    BaseFile.sync_to_disk_sync = write
    BaseFile.sync_to_disk = write_async

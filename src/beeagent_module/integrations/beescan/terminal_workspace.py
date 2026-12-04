import os
from contextlib import contextmanager

from beeagent_module.integrations.beescan.review_source import (
    open_child,
    open_directory,
)


@contextmanager
def case_workspace(host, case_id, actor, *, create=False):
    host.conversations.owned(case_id, actor)
    directory = open_directory(host.storage / "runs" / case_id / "module-beescan")
    workspace = None
    try:
        if create:
            try:
                os.mkdir("workspace", 0o700, dir_fd=directory)
                os.fsync(directory)
            except FileExistsError:
                pass
        workspace = open_child(directory, "workspace", private=True)
        yield workspace
    finally:
        if workspace is not None:
            os.close(workspace)
        os.close(directory)

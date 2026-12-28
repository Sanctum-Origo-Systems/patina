from __future__ import annotations

import sys

from mcp.server.fastmcp import FastMCP

from patina.mcp import (
    tools_autonomy,
    tools_beliefs,
    tools_catch_up,
    tools_journal,
    tools_objectives,
    tools_profile,
    tools_session,
    tools_style,
)
from patina.store import get_db_path, init_db
from patina.version import installed_version, version_text

mcp = FastMCP("patina-core")
# FastMCP takes no version argument; unset, clients are told the mcp library's version.
mcp._mcp_server.version = installed_version()

tools_catch_up.register(mcp)
tools_beliefs.register(mcp)
tools_style.register(mcp)
tools_journal.register(mcp)
tools_profile.register(mcp)
tools_objectives.register(mcp)
tools_autonomy.register(mcp)
tools_session.register(mcp)


def main():
    if "--version" in sys.argv[1:]:
        print(version_text())
        return
    db_path = get_db_path()
    init_db(db_path)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()

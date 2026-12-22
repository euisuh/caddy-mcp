"""Exercise the registry executable from the locally built wheel over stdio."""

import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main(wheel: str, *uv_options: str) -> None:
    package = json.loads(Path("server.json").read_text())["packages"][0]
    with TemporaryDirectory() as tools:
        params = StdioServerParameters(
            command=package["runtimeHint"],
            args=[*uv_options, "--python", sys.executable, "--from", str(Path(wheel).resolve()), package["identifier"]],
            env={"CADDY_READ_ONLY": "1", "MCP_TRANSPORT": "stdio", "UV_TOOL_DIR": tools},
        )
        async with asyncio.timeout(120), stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                names = {tool.name for tool in (await session.list_tools()).tools}
                assert "get_config" in names
                assert "patch_config" not in names


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))

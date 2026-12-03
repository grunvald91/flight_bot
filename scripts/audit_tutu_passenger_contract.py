"""Read-only live contract audit. Never invokes booking or any other MCP tool."""
import asyncio
import json

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

URL = "https://mcp.tutu.ru/mcp"


async def main():
    async with asyncio.timeout(45):
        async with streamable_http_client(URL) as (read, write, _):
            async with ClientSession(read, write) as session:
                info = await session.initialize()
                print("Server:", info.serverInfo.name, info.serverInfo.version)
                tools = []
                cursor = None
                while True:
                    page = await session.list_tools(cursor=cursor)
                    tools.extend(page.tools)
                    cursor = page.nextCursor
                    if not cursor:
                        break
                print("Tool names:", ", ".join(sorted(t.name for t in tools)))
                for tool in tools:
                    if any(term in tool.name.lower() for term in
                           ("checkout", "passenger", "booking", "document", "register")):
                        print(json.dumps({"name": tool.name, "description": tool.description,
                                          "inputSchema": tool.inputSchema,
                                          "outputSchema": getattr(tool, "outputSchema", None)},
                                         ensure_ascii=False, indent=2))
                if not any(t.name == "register_checkout_passengers" for t in tools):
                    print("WARNING: register_checkout_passengers is absent from live tool inventory")


if __name__ == "__main__":
    asyncio.run(main())

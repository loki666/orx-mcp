import asyncio, sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    params = StdioServerParameters(command=sys.executable, args=["../server/orx_mcp_server.py"])
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = await s.list_tools()
            print("TOOLS:", [t.name for t in tools.tools])
            async def call(name, **a):
                res = await s.call_tool(name, a)
                for c in res.content:
                    if c.type == "text": print(f"{name}{a} ->", c.text[:400])
                    else: print(f"{name} -> {c.type} {getattr(c,'mimeType','')} {len(getattr(c,'data',''))} b64 chars")
                if res.is_error: print("  (isError)")
            await call("game_status")
            await call("list_objects")
            await call("get_config_section", section="Player")
            await call("set_config_value", section="Enemy", key="Color", value="(0, 255, 0)")
            await call("set_config_value", section="Enemy", key="Position", value="(0, -100, 0)")
            await call("create_object", config_section="Enemy")
            await call("get_config_value", section="Player", key="Size")
            await call("run_commands", commands=["Object.FindNext Player", "Object.SetRotation ^ 45", "Bogus.Cmd"])
            await call("list_commands", prefix="Camera.SetZ")
            await call("take_screenshot")
            await call("get_logs")
asyncio.run(main())

"""Export/check the SDK tool schemas used by the dependency-light app client."""
import argparse
import asyncio
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent_tools.assistant import ALLOWED


async def main():
    from mcp import Client, StdioServerParameters
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    parameters = StdioServerParameters(command=sys.executable, args=[str(ROOT / 'agent_entry.py'),
        '--backend-url', 'http://127.0.0.1:1/api/v1/workspace', '--workspace', str(ROOT)])
    async with Client(parameters) as client:
        tools = (await client.list_tools()).tools
    result = [{'name': t.name, 'description': t.description or '', 'input_schema': t.input_schema}
              for t in tools if t.name in ALLOWED]
    assert {t['name'] for t in result} == ALLOWED
    path = ROOT / 'agent_tools/assistant_tools.json'
    if args.check:
        assert json.loads(path.read_text(encoding='utf-8')) == result
        print('App catalog matches actual MCP SDK inventory; no backend or model calls')
    else:
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        print('Exported six tool definitions; no backend or model calls')


if __name__ == '__main__':
    asyncio.run(main())

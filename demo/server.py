"""The MCP server in the demo: a chat tool, a test runner that always fails, and a tool worth paying for."""

import json
import sys

for line in sys.stdin:
    message = json.loads(line)
    failed = message["params"]["name"] == "run_tests"
    text = "AssertionError: assert total == 42" if failed else "ok"
    result = {"content": [{"type": "text", "text": text}], "isError": failed}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)

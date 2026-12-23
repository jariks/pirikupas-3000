"""Install the listing extension into an existing Vinted MCP source checkout.

Usage: python integrations/vinted-mcp/install.py /path/to/vinted-mcp/source
Then build that MCP with its usual npm run bundle. No auth files are changed.
"""
import shutil
import re
import sys
from pathlib import Path

target = Path(sys.argv[1])
index = target / "src/index.ts"
source = index.read_text()
if 'from "./tools/publishing"' not in source:
    source = 'import { handlePublishing, publishingTools } from "./tools/publishing";\n' + source
    source = source.replace("...messagingTools];", "...messagingTools, ...publishingTools];")
    needle = "      const apiClient = getClient();"
    if needle not in source or "...publishingTools];" not in source:
        raise SystemExit("Vinted MCP structure changed; inspect index.ts before installing")
    source = source.replace(needle,
        '      if (publishingTools.some(tool => tool.name === name)) {\n'
        '        const result = await handlePublishing(name, args);\n'
        '        return { content: [{ type: "text", text: JSON.stringify(result) }] };\n'
        '      }\n' + needle, 1)
    index.write_text(source)
shutil.copyfile(Path(__file__).with_name("publishing.ts"), target / "src/tools/publishing.ts")
test = target / 'tests/mcp-server.test.cjs'
if test.exists():
    tests = test.read_text()
    match = re.search(r'assert\.deepEqual\(names\.sort\(\), \[[\s\S]*?\](?:\.sort\(\))?\);', tests)
    if match:
        block = match.group(0)
        for name in ('get_listing_snapshot', 'inspect_listing_form', 'prepare_listing', 'publish_listing'):
            if f'"{name}"' not in block:
                block = block.replace('    "prepare_message",', f'    "{name}",\n    "prepare_message",')
        block = block.replace('  ]);', '  ].sort());')
        tests = tests[:match.start()] + block + tests[match.end():]
        test.write_text(tests)
shutil.copyfile(Path(__file__).with_name('publishing.test.cjs'), target / 'tests/publishing.test.cjs')

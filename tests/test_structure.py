"""Structural constraints from PLAN.md §12."""

import ast
import sys
from pathlib import Path

import agent_chat

CLIENT = Path(agent_chat.__file__).parent / "client.py"


def test_client_imports_only_stdlib():
    tree = ast.parse(CLIENT.read_text())
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "client.py must not use relative (package) imports"
            modules.add(node.module.split(".")[0])
    non_stdlib = sorted(m for m in modules if m not in sys.stdlib_module_names and m != "__future__")
    assert non_stdlib == [], f"client.py imports non-stdlib modules: {non_stdlib}"

#!/usr/bin/env python3
"""Thymisou (`tymis`) shared cross-agent memory & context CLI."""
import sys

if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == 'hook':
        from memory_engine.hooks.runner import main as hook_main
        raise SystemExit(hook_main(sys.argv[2:]))
    if len(sys.argv) > 3 and sys.argv[1] == '--root' and sys.argv[3] == 'hook':
        from memory_engine.hooks.runner import main as hook_main
        raise SystemExit(hook_main(['--root', sys.argv[2], *sys.argv[4:]]))
    if len(sys.argv) > 2 and sys.argv[1].startswith('--root=') and sys.argv[2] == 'hook':
        from memory_engine.hooks.runner import main as hook_main
        raise SystemExit(hook_main(['--root', sys.argv[1].split('=', 1)[1], *sys.argv[3:]]))

from memory_engine.cli import myself_main as main

if __name__ == '__main__':
    raise SystemExit(main())

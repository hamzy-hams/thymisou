#!/usr/bin/env python3
"""Shared personal context & memory CLI, rooted next to this file rather than the caller's cwd."""
import sys

if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == 'hook':
        # Agent hook fast path: avoid loading the full CLI (see docs/system/hooks.md).
        from memory_engine.hooks.runner import main as hook_main
        raise SystemExit(hook_main(sys.argv[2:]))
    if len(sys.argv) > 3 and sys.argv[1] == '--root' and sys.argv[3] == 'hook':
        from memory_engine.hooks.runner import main as hook_main
        raise SystemExit(hook_main(['--root', sys.argv[2], *sys.argv[4:]]))
    if len(sys.argv) > 2 and sys.argv[1].startswith('--root=') and sys.argv[2] == 'hook':
        from memory_engine.hooks.runner import main as hook_main
        raise SystemExit(hook_main(['--root', sys.argv[1].split('=', 1)[1], *sys.argv[3:]]))

try:
    from personal_app.cli import main
except ModuleNotFoundError as exc:
    if exc.name not in ('personal_app', 'personal_app.cli'):
        raise
    from memory_engine.cli import myself_main as main

if __name__ == '__main__':
    raise SystemExit(main())

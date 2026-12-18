"""Self-healing ArgumentParser shared across myself and memory_engine CLIs."""
from __future__ import annotations

import argparse
import difflib
import re
import sys
from typing import Any


class HelpfulArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that reports subcommand-scoped usage, valid options, and closest hints."""

    def __init__(
        self,
        *args: Any,
        skip_value_flags: tuple[str, ...] = ("--root",),
        extra_choice_hints: dict[str, str] | None = None,
        extra_flag_hints: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._skip_value_flags = set(skip_value_flags)
        self._extra_choice_hints = dict(extra_choice_hints or {})
        self._extra_flag_hints = dict(extra_flag_hints or {})
        self._last_argv: list[str] = []

    def parse_args(self, args: Any = None, namespace: Any = None) -> argparse.Namespace:
        self._last_argv = list(sys.argv[1:] if args is None else args)
        return super().parse_args(args, namespace)

    def parse_known_args(self, args: Any = None, namespace: Any = None) -> tuple[argparse.Namespace, list[str]]:
        if not self._last_argv:
            self._last_argv = list(sys.argv[1:] if args is None else args)
        return super().parse_known_args(args, namespace)

    def _subparser_map(self) -> dict[str, argparse.ArgumentParser]:
        mapping: dict[str, argparse.ArgumentParser] = {}
        for action in self._actions:
            if isinstance(action, argparse._SubParsersAction) and isinstance(action.choices, dict):
                mapping.update(action.choices)
        return mapping

    def _value_taking_options(self) -> set[str]:
        flags = set(self._skip_value_flags)
        for action in self._actions:
            if action.option_strings and action.nargs != 0:
                flags.update(action.option_strings)
        return flags

    def _find_active_subparser(self) -> argparse.ArgumentParser | None:
        sub_map = self._subparser_map()
        if not sub_map:
            return None
        value_flags = self._value_taking_options()
        skip_next = False
        for tok in self._last_argv:
            if skip_next:
                skip_next = False
                continue
            if tok == "--":
                break
            if tok in value_flags:
                skip_next = True
                continue
            if any(tok.startswith(f"{flag}=") for flag in value_flags) or tok.startswith("-"):
                continue
            if tok in sub_map:
                return sub_map[tok]
        return None

    @staticmethod
    def _visible_option_strings(parser: argparse.ArgumentParser) -> list[str]:
        opts: list[str] = []
        for action in parser._actions:
            if action.help is argparse.SUPPRESS:
                continue
            for opt in action.option_strings:
                if opt not in ("-h", "--help"):
                    opts.append(opt)
        return opts

    @staticmethod
    def _action_label(action: argparse.Action) -> str:
        if action.option_strings:
            base = ", ".join(action.option_strings)
            if action.choices is not None:
                choices_txt = ",".join(str(c) for c in action.choices if str(c) != "")
                base = f"{base} {{{choices_txt}}}"
            elif action.nargs != 0 and isinstance(action.metavar, str) and action.metavar:
                base = f"{base} {action.metavar}"
        else:
            base = action.metavar if isinstance(action.metavar, str) else action.dest
            if action.choices is not None:
                choices_txt = ",".join(str(c) for c in action.choices if str(c) != "")
                base = f"{base} {{{choices_txt}}}"
        if getattr(action, "required", False):
            base += " (required)"
        return base

    @classmethod
    def _format_compact_options(cls, parser: argparse.ArgumentParser) -> str:
        rows: list[str] = []
        for action in parser._actions:
            if action.help is argparse.SUPPRESS:
                continue
            if action.option_strings == ["-h", "--help"]:
                continue
            if isinstance(action, argparse._SubParsersAction):
                continue
            label = cls._action_label(action)
            help_txt = (action.help or "").strip()
            rows.append(f"  {label:<32} {help_txt}".rstrip())
        if not rows:
            return ""
        shown = rows[:28]
        if len(rows) > 28:
            shown.append(f"  ... (+{len(rows) - 28} more; run '{parser.prog} --help')")
        return "Valid arguments:\n" + "\n".join(shown) + "\n"

    def _format_compact_subcommands(self) -> str:
        rows: list[str] = []
        for action in self._actions:
            if not isinstance(action, argparse._SubParsersAction):
                continue
            for choice_action in getattr(action, "_choices_actions", ()):
                if choice_action.help is argparse.SUPPRESS:
                    continue
                label = choice_action.metavar or choice_action.dest
                help_txt = (choice_action.help or "").strip()
                rows.append(f"  {label:<28} {help_txt}".rstrip())
        if not rows:
            return ""
        shown = rows[:28]
        if len(rows) > 28:
            shown.append(f"  ... (+{len(rows) - 28} more; run '{self.prog} --help')")
        return "Subcommands:\n" + "\n".join(shown) + "\n"

    @staticmethod
    def _closest_flags(flag: str, valid_opts: list[str]) -> list[str]:
        norm_flag = flag.lstrip("-")
        if not norm_flag:
            return []
        by_norm: dict[str, list[str]] = {}
        for opt in valid_opts:
            if opt == flag:
                continue
            key = opt.lstrip("-")
            if key:
                by_norm.setdefault(key, []).append(opt)
        matched_keys = difflib.get_close_matches(norm_flag, list(by_norm.keys()), n=2, cutoff=0.65)
        out: list[str] = []
        for k in matched_keys:
            out.append(by_norm[k][0])
        return out

    def error(self, message: str) -> None:
        sub_map = self._subparser_map()
        target: argparse.ArgumentParser = self
        if sub_map:
            sub = self._find_active_subparser()
            if sub is not None and (
                message.startswith("unrecognized arguments:")
                or message.startswith("the following arguments are required:")
            ):
                target = sub

        hints: list[str] = []
        target_flag_hints = getattr(target, "_extra_flag_hints", {})
        target_opts = self._visible_option_strings(target)
        parent_opts = self._visible_option_strings(self) if target is not self else []

        if message.startswith("unrecognized arguments:"):
            raw_tail = message.split(":", 1)[1].strip()
            valid_opts = target_opts + parent_opts
            seen_bad: set[str] = set()
            for tok in raw_tail.split():
                if not tok.startswith("-"):
                    continue
                flag = tok.split("=", 1)[0]
                if flag in seen_bad:
                    continue
                seen_bad.add(flag)
                if target is not self and flag in target_opts and flag not in parent_opts:
                    hints.append(f"Put {flag} AFTER the subcommand, e.g.: {target.prog} {flag}")
                elif flag in target_flag_hints:
                    hints.append(f"For {flag}, use: {target_flag_hints[flag]}")
                elif flag in self._extra_flag_hints:
                    hints.append(f"For {flag}, use: {self._extra_flag_hints[flag]}")
                else:
                    matches = self._closest_flags(flag, valid_opts)
                    if matches:
                        hints.append(f"Did you mean {' or '.join(matches)} (for {flag})?")
        else:
            m_choice = re.search(r"invalid choice: '([^']+)'", message)
            if m_choice:
                bad = m_choice.group(1)
                if bad in target_flag_hints:
                    hints.append(f"For '{bad}', use: {target_flag_hints[bad]}")
                elif bad in self._extra_choice_hints:
                    hints.append(f"Did you mean: {self._extra_choice_hints[bad]}?")
                elif sub_map and target is self:
                    matches = difflib.get_close_matches(bad, sorted(sub_map.keys()), n=3, cutoff=0.6)
                    if matches:
                        hints.append(f"Did you mean: {', '.join(matches)}?")
            if target_flag_hints or self._extra_flag_hints:
                for tok in self._last_argv:
                    if not tok.startswith("-"):
                        continue
                    flag = tok.split("=", 1)[0]
                    hint_val = target_flag_hints.get(flag) or self._extra_flag_hints.get(flag)
                    if hint_val and f"For {flag}, use: {hint_val}" not in hints:
                        hints.append(f"For {flag}, use: {hint_val}")

        parts = [target.format_usage(), f"{target.prog}: error: {message}\n"]
        for hint in hints:
            parts.append(f"Hint: {hint}\n")
        if target is not self or not sub_map:
            opts_block = self._format_compact_options(target)
            if opts_block:
                parts.append(opts_block)
        else:
            subs_block = self._format_compact_subcommands()
            if subs_block:
                parts.append(subs_block)
        self.exit(2, "".join(parts))

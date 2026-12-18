"""Zero-dependency Python stdlib MCP stdio server for Thymisou (`tymis mcp`).

Supports both standard MCP newline-delimited JSON-RPC 2.0 (`stdio` transport)
and `Content-Length` framed JSON-RPC messages for broad IDE client compatibility
(Cursor, Windsurf, Claude Desktop, and custom MCP hosts).
"""
from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path
import re
import sys
from typing import Any, BinaryIO

from .brand import PUBLIC_PACKAGE, cli_prog
from .cli import source_paths
from .composer import compose_context, serialize_context
from .filesystem import bank_root
from . import llm, reading
from .store import BASES, KINDS, Store, default_directory

SUPPORTED_PROTOCOL_VERSIONS = ('2025-06-18', '2025-03-26', '2024-11-05')
DEFAULT_PROTOCOL_VERSION = '2024-11-05'
SERVER_VERSION = '0.1.0'

_SLUG_RE = re.compile(r'[^a-z0-9]+')


def _slugify(text: str) -> str:
    slug = _SLUG_RE.sub('_', (text or '').strip().lower()).strip('_')
    return slug[:48] or 'note'


def _tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            'name': 'memory_context',
            'description': (
                'Load relevant personal/project memories and core boot context for a topic. '
                'Call this at the start of a session or when switching tasks.'
            ),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'topic': {'type': 'string', 'description': 'Topic, project, or question to retrieve context for.'},
                    'profile': {
                        'type': 'string',
                        'enum': ['quick', 'focused', 'full', 'memory-only'],
                        'description': 'Context depth profile (default: focused).',
                    },
                    'include_core': {'type': 'boolean', 'description': 'Include views/boot.md core summary (default: true).'},
                    'budget_bytes': {'type': 'integer', 'description': 'Max output bytes (default: 16000).'},
                },
                'required': ['topic'],
            },
        },
        {
            'name': 'memory_search',
            'description': 'Search active or historical memory records by one or more queries using FTS5.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'queries': {
                        'type': 'array',
                        'items': {'type': 'string'},
                        'description': 'One or more search query strings.',
                    },
                    'scope': {'type': 'string', 'description': 'Optional scope filter (e.g. global, project:foo).'},
                    'kind': {'type': 'string', 'enum': list(KINDS), 'description': 'Optional record kind filter.'},
                    'status': {'type': 'string', 'description': 'Optional status filter (active, outdated, retracted, disputed).'},
                    'limit': {'type': 'integer', 'description': 'Max results per query (default: 5).'},
                },
                'required': ['queries'],
            },
        },
        {
            'name': 'memory_read',
            'description': (
                'Read a specific memory record by ID or key. Returns its SHA-256 digest '
                '(required as expected_digest before calling memory_revise or memory_retract) and content.'
            ),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'target': {'type': 'string', 'description': 'Record ID, canonical key, or bank-relative path.'},
                    'section': {'type': 'string', 'description': 'Optional Markdown heading substring to read.'},
                    'query': {'type': 'string', 'description': 'Optional passage query within the document.'},
                    'outline': {'type': 'boolean', 'description': 'Return only heading outline (default: false).'},
                    'show_meta': {'type': 'boolean', 'description': 'Return full metadata & raw body JSON (default: false).'},
                },
                'required': ['target'],
            },
        },
        {
            'name': 'memory_remember',
            'description': 'Create a new Markdown-backed memory record with provenance metadata and SHA-256 evidence.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'title': {'type': 'string', 'description': 'Short descriptive title.'},
                    'body': {'type': 'string', 'description': 'Markdown body text.'},
                    'key': {'type': 'string', 'description': 'Canonical dot-separated key (auto-generated if omitted).'},
                    'topic': {'type': 'string', 'description': 'Topic category (defaults to key prefix or general).'},
                    'kind': {'type': 'string', 'enum': list(KINDS), 'description': 'Record kind (default: fact).'},
                    'scope': {'type': 'string', 'description': 'Scope such as global or project:<name> (default: global).'},
                    'basis': {'type': 'string', 'enum': list(BASES), 'description': 'Epistemic basis (default: explicit).'},
                    'sources': {
                        'type': 'array',
                        'items': {'type': 'string'},
                        'description': 'Evidence URIs or bank-relative paths (default: ["conversation:mcp"]).',
                    },
                    'summary': {'type': 'string', 'description': 'One-paragraph summary (required when pinned=true).'},
                    'pinned': {'type': 'boolean', 'description': 'Pin to views/boot.md core context (default: false).'},
                },
                'required': ['title', 'body'],
            },
        },
        {
            'name': 'memory_revise',
            'description': (
                'Revise an existing memory record safely using compare-and-swap (expected_digest from memory_read). '
                'Protects against lost updates and accidental >50% body shrinkage.'
            ),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'record_id_or_key': {'type': 'string', 'description': 'Exact record ID or canonical key.'},
                    'expected_digest': {'type': 'string', 'description': 'Current SHA-256 digest returned by memory_read.'},
                    'body': {'type': 'string', 'description': 'Complete updated Markdown body.'},
                    'title': {'type': 'string', 'description': 'Optional updated title.'},
                    'basis': {'type': 'string', 'enum': list(BASES), 'description': 'Optional updated basis.'},
                    'sources': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Optional replacement sources.'},
                    'summary': {'type': 'string', 'description': 'Required if revising a pinned core record.'},
                    'allow_shrink': {'type': 'boolean', 'description': 'Allow >50% body length reduction (default: false).'},
                },
                'required': ['record_id_or_key', 'expected_digest', 'body'],
            },
        },
        {
            'name': 'memory_retract',
            'description': 'Retract an active memory record with a reason and compare-and-swap expected_digest.',
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'record_id': {'type': 'string', 'description': 'Exact record ID to retract.'},
                    'expected_digest': {'type': 'string', 'description': 'Current SHA-256 digest from memory_read.'},
                    'status': {
                        'type': 'string',
                        'enum': ['retracted', 'outdated'],
                        'description': 'Target status label (default: retracted).',
                    },
                    'reason': {'type': 'string', 'description': 'Why this record is being retracted.'},
                },
                'required': ['record_id', 'expected_digest', 'reason'],
            },
        },
        {
            'name': 'llm_ask',
            'description': (
                'Offload heavy document/file reading or summarization to the configured stateless LLM worker '
                '(OpenAI-compatible cloud or local Ollama/llama.cpp) to keep the main IDE context lean.'
            ),
            'inputSchema': {
                'type': 'object',
                'properties': {
                    'prompt': {'type': 'string', 'description': 'Question or extraction instruction.'},
                    'files': {
                        'type': 'array',
                        'items': {'type': 'string'},
                        'description': 'Optional file paths (text or image) to attach.',
                    },
                    'model': {'type': 'string', 'description': 'Optional model ID or configured alias.'},
                },
                'required': ['prompt'],
            },
        },
    ]


class McpServer:
    """In-process JSON-RPC 2.0 MCP handler backed by a single memory bank root."""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()

    def _resources(self) -> list[dict[str, Any]]:
        items = [
            {
                'uri': 'thymisou://bank/boot',
                'name': 'Core memory boot view',
                'description': 'Compiled views/boot.md containing pinned identity, rules, and core memories.',
                'mimeType': 'text/markdown',
            },
        ]
        if (self.root / 'AGENTS.md').is_file():
            items.append({
                'uri': 'thymisou://bank/agents',
                'name': 'Memory bank AGENTS.md',
                'description': 'Bank-level agent instructions and protocol rules.',
                'mimeType': 'text/markdown',
            })
        return items

    def _read_resource(self, uri: str) -> dict[str, Any]:
        if uri == 'thymisou://bank/boot':
            boot_path = self.root / 'views/boot.md'
            if not boot_path.is_file():
                Store(self.root).sync()
            text = boot_path.read_text(encoding='utf-8') if boot_path.is_file() else ''
            return {'contents': [{'uri': uri, 'mimeType': 'text/markdown', 'text': text}]}
        if uri == 'thymisou://bank/agents':
            agents_path = self.root / 'AGENTS.md'
            if not agents_path.is_file():
                raise ValueError('AGENTS.md not found in memory bank')
            return {'contents': [{'uri': uri, 'mimeType': 'text/markdown', 'text': agents_path.read_text(encoding='utf-8')}]}
        raise ValueError(f'Unknown resource URI: {uri}')

    def _call_tool(self, name: str, args: dict[str, Any]) -> str:
        if name == 'memory_context':
            topic = str(args.get('topic') or '').strip()
            raw_profile = str(args.get('profile') or 'focused').strip().lower()
            profile = 'focused' if raw_profile == 'quick' else raw_profile
            if profile not in ('full', 'focused', 'memory-only'):
                raise ValueError(f'Invalid profile: {raw_profile}')
            include_core = args.get('include_core', True)
            budget = int(args.get('budget_bytes') or 16000)
            ctx = compose_context(
                self.root,
                query=topic,
                no_core=not bool(include_core),
                profile=profile,
                budget_bytes=budget,
                output_format='text',
                include_activity=False,
                include_router=False,
            )
            return serialize_context(ctx, json_output=False)

        if name == 'memory_search':
            raw_queries = args.get('queries')
            if isinstance(raw_queries, str):
                queries = [raw_queries]
            elif isinstance(raw_queries, list):
                queries = [str(q).strip() for q in raw_queries if str(q).strip()]
            else:
                queries = []
            if not queries:
                raise ValueError('queries must contain at least one non-empty string')
            limit = max(1, min(int(args.get('limit') or 5), 25))
            filters: dict[str, Any] = {}
            if args.get('kind'):
                filters['kind'] = str(args['kind'])
            if args.get('status'):
                filters['status'] = str(args['status'])
            history = filters.get('status') not in (None, '', 'active')
            store = Store(self.root)
            if len(queries) == 1:
                rows = store.search(queries[0], limit=limit, history=history, scope=args.get('scope'), **filters)
                return json.dumps({'query': queries[0], 'results': rows}, ensure_ascii=False, indent=2)
            grouped = store.search_many(queries, limit=limit, history=history, scope=args.get('scope'), **filters)
            return json.dumps({'results_by_query': grouped}, ensure_ascii=False, indent=2)

        if name == 'memory_read':
            target = str(args.get('target') or '').strip()
            if not target:
                raise ValueError('target is required')
            store = Store(self.root)
            if args.get('show_meta'):
                rows = store.show(target, history=False)
                return json.dumps(rows, ensure_ascii=False, indent=2)
            payload = reading.read(
                store,
                target,
                outline=bool(args.get('outline', False)),
                section=args.get('section') or None,
                query=args.get('query') or None,
            )
            return json.dumps(payload, ensure_ascii=False, indent=2)

        if name == 'memory_remember':
            title = str(args.get('title') or '').strip()
            body = str(args.get('body') or '').strip()
            if not title or not body:
                raise ValueError('title and body are required')
            kind = str(args.get('kind') or 'fact').strip()
            key = str(args.get('key') or '').strip() or f'{kind}.{_slugify(title)}'
            topic = str(args.get('topic') or '').strip() or (key.split('.')[0] if '.' in key else 'general')
            scope = str(args.get('scope') or 'global').strip()
            basis = str(args.get('basis') or 'explicit').strip()
            pinned = bool(args.get('pinned', False))
            summary = args.get('summary')
            raw_sources = args.get('sources') or ['conversation:mcp']
            if not isinstance(raw_sources, list) or not raw_sources:
                raw_sources = ['conversation:mcp']
            store = Store(self.root)
            directory = store.root / default_directory(store.today, kind, key, topic)
            resolved_sources = source_paths(store.root, [str(s) for s in raw_sources], directory)
            result = store.remember(
                key=key,
                title=title,
                text=body,
                topic=topic,
                kind=kind,
                basis=basis,
                sources=resolved_sources,
                scope=scope,
                observed_at=date.today().isoformat(),
                pinned=pinned,
                summary=summary,
                actor='mcp',
            )
            return json.dumps(result, ensure_ascii=False, indent=2)

        if name == 'memory_revise':
            ident = str(args.get('record_id_or_key') or '').strip()
            expected_digest = str(args.get('expected_digest') or '').strip()
            body = str(args.get('body') or '').strip()
            if not ident or not expected_digest or not body:
                raise ValueError('record_id_or_key, expected_digest, and body are required')
            store = Store(self.root)
            old_rows = store.show(ident, history=True)
            exact_row = next((r for r in old_rows if r['metadata'].get('id') == ident), None)
            if exact_row is not None:
                target_row = exact_row
                resolved_id = ident
            else:
                try:
                    active_rows = [r for r in store.show(ident, history=False) if r['metadata'].get('id')]
                except ValueError:
                    active_rows = []
                if len(active_rows) == 1 and not active_rows[0].get('unresolved_conflicts') and active_rows[0]['digest'] == expected_digest:
                    target_row = active_rows[0]
                    resolved_id = target_row['metadata']['id']
                else:
                    raise ValueError(
                        f"Could not uniquely resolve '{ident}' with expected_digest; call memory_read first and pass exact record ID and latest digest."
                    )
            old = target_row['metadata']
            target_dir = (store.root / target_row['path']).parent
            raw_sources = args.get('sources') or list(old.get('sources', [])) or ['conversation:mcp']
            resolved_sources = source_paths(store.root, [str(s) for s in raw_sources], target_dir)
            basis = str(args.get('basis') or old['basis']).strip()
            pinned = bool(old.get('pinned', False))
            summary = args.get('summary')
            if pinned and summary is None:
                raise ValueError('Revising a pinned core memory requires a new summary so views/boot.md stays updated')
            new_kind = 'fact' if old['kind'] == 'inference' and basis != 'inferred' else old['kind']
            result = store.remember(
                key=old['key'],
                title=str(args.get('title') or old['title']).strip(),
                text=body,
                topic=old['topic'],
                kind=new_kind,
                basis=basis,
                sources=resolved_sources,
                scope=old['scope'],
                previous=resolved_id,
                expected_digest=expected_digest,
                observed_at=date.today().isoformat(),
                valid_from=old.get('valid_from'),
                valid_until=old.get('valid_until'),
                aliases=old.get('aliases', []),
                pinned=pinned,
                summary=summary,
                boot_order=old.get('boot_order', 100),
                actor='mcp',
                allow_shrink=bool(args.get('allow_shrink', False)),
            )
            return json.dumps(result, ensure_ascii=False, indent=2)

        if name == 'memory_retract':
            record_id = str(args.get('record_id') or '').strip()
            expected_digest = str(args.get('expected_digest') or '').strip()
            reason = str(args.get('reason') or '').strip()
            if not record_id or not expected_digest or not reason:
                raise ValueError('record_id, expected_digest, and reason are required')
            store = Store(self.root)
            rows = store.show(record_id, history=True)
            target_row = next((r for r in rows if r['metadata'].get('id') == record_id), None)
            if target_row is None:
                raise ValueError(f'memory_retract requires an exact record_id; not found: {record_id}')
            old = target_row['metadata']
            target_dir = (store.root / target_row['path']).parent
            resolved_sources = source_paths(store.root, list(old.get('sources', [])) or ['conversation:mcp'], target_dir)
            result = store.remember(
                key=old['key'],
                title=old['title'],
                text=reason,
                topic=old['topic'],
                kind=old['kind'],
                basis=old['basis'],
                sources=resolved_sources,
                scope=old['scope'],
                previous=record_id,
                expected_digest=expected_digest,
                observed_at=date.today().isoformat(),
                aliases=old.get('aliases', []),
                pinned=False,
                retract=True,
                actor='mcp',
            )
            return json.dumps(result, ensure_ascii=False, indent=2)

        if name == 'llm_ask':
            prompt = str(args.get('prompt') or '').strip()
            if not prompt:
                raise ValueError('prompt is required')
            if not llm.is_configured():
                raise ValueError(
                    f'Stateless LLM worker is not configured. Create {llm.config_path()} '
                    'or set TYMIS_LLM_BASE_URL + TYMIS_LLM_MODEL (or MYSELF_LLM_*).'
                )
            cfg = llm.resolve_config(model=args.get('model') or None)
            content_parts: list[Any] = []
            text_blocks: list[str] = []
            for spec in args.get('files') or ():
                spec_s = str(spec)
                if llm.is_image_spec(spec_s):
                    label, img_part = llm.read_image_part(spec_s)
                    content_parts.append({'type': 'text', 'text': f'Attached image: {label}'})
                    content_parts.append(img_part)
                else:
                    text_blocks.append(f'--- FILE: {spec_s} ---\n{llm.read_file_spec(spec_s)}')
            combined = '\n\n'.join([*text_blocks, prompt]) if text_blocks else prompt
            if content_parts:
                user_content: Any = [*content_parts, {'type': 'text', 'text': combined}]
            else:
                user_content = combined
            res = llm.call_chat(cfg, [{'role': 'user', 'content': user_content}])
            return str(res.get('content') or '')

        raise ValueError(f'Unknown tool: {name}')

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Invalid Request'}}
        msg_id = msg.get('id')
        method = msg.get('method')
        params = msg.get('params') if isinstance(msg.get('params'), dict) else {}

        # Notifications carry no id and must not receive a response.
        if msg_id is None:
            return None

        if method == 'initialize':
            req_ver = str(params.get('protocolVersion') or '')
            version = req_ver if req_ver in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            return {
                'jsonrpc': '2.0',
                'id': msg_id,
                'result': {
                    'protocolVersion': version,
                    'capabilities': {
                        'tools': {'listChanged': False},
                        'resources': {'listChanged': False},
                    },
                    'serverInfo': {'name': PUBLIC_PACKAGE, 'version': SERVER_VERSION},
                },
            }

        if method == 'ping':
            return {'jsonrpc': '2.0', 'id': msg_id, 'result': {}}

        if method == 'resources/list':
            return {'jsonrpc': '2.0', 'id': msg_id, 'result': {'resources': self._resources()}}

        if method == 'resources/read':
            uri = str(params.get('uri') or '')
            try:
                return {'jsonrpc': '2.0', 'id': msg_id, 'result': self._read_resource(uri)}
            except Exception as exc:
                return {'jsonrpc': '2.0', 'id': msg_id, 'error': {'code': -32002, 'message': str(exc)}}

        if method == 'tools/list':
            return {'jsonrpc': '2.0', 'id': msg_id, 'result': {'tools': _tool_definitions()}}

        if method == 'tools/call':
            tool_name = str(params.get('name') or '')
            tool_args = params.get('arguments') if isinstance(params.get('arguments'), dict) else {}
            try:
                out_text = self._call_tool(tool_name, tool_args)
                return {
                    'jsonrpc': '2.0',
                    'id': msg_id,
                    'result': {'content': [{'type': 'text', 'text': out_text}], 'isError': False},
                }
            except Exception as exc:
                return {
                    'jsonrpc': '2.0',
                    'id': msg_id,
                    'result': {'content': [{'type': 'text', 'text': f'Error: {exc}'}], 'isError': True},
                }

        return {
            'jsonrpc': '2.0',
            'id': msg_id,
            'error': {'code': -32601, 'message': f'Method not found: {method}'},
        }

    def serve(self, stdin_buf: BinaryIO | None = None, stdout_buf: BinaryIO | None = None) -> int:
        in_stream = stdin_buf if stdin_buf is not None else sys.stdin.buffer
        out_stream = stdout_buf if stdout_buf is not None else sys.stdout.buffer
        while True:
            raw_line = in_stream.readline()
            if not raw_line:
                break
            stripped = raw_line.strip()
            if not stripped:
                continue

            framed = False
            payload_bytes: bytes
            if stripped.lower().startswith(b'content-length:'):
                framed = True
                headers = {b'content-length': stripped.split(b':', 1)[1].strip()}
                while True:
                    hdr = in_stream.readline()
                    if not hdr or hdr in (b'\r\n', b'\n'):
                        break
                    if b':' in hdr:
                        k, v = hdr.split(b':', 1)
                        headers[k.strip().lower()] = v.strip()
                try:
                    length = int(headers[b'content-length'])
                except (KeyError, ValueError):
                    continue
                payload_bytes = in_stream.read(length)
            else:
                payload_bytes = stripped

            try:
                msg = json.loads(payload_bytes.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                resp = {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'Parse error'}}
            else:
                resp = self.handle_message(msg)

            if resp is None:
                continue
            body = json.dumps(resp, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            if framed:
                out_stream.write(f'Content-Length: {len(body)}\r\n\r\n'.encode('ascii') + body)
            else:
                out_stream.write(body + b'\n')
            out_stream.flush()
        return 0


def main(argv: list[str] | None = None, *, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=f'{cli_prog()} mcp',
        description='Run the Thymisou zero-dependency stdio MCP server.',
    )
    parser.add_argument('--root', type=Path, default=root or bank_root(), help='Memory bank root directory')
    args = parser.parse_args(argv)
    server = McpServer(args.root)
    return server.serve()

"""Budget complete records; never truncate provenance or conflict warnings."""
from copy import deepcopy
import json


def shorten_item(item, maximum=400):
    from .store import bounded
    changed = False
    for key in ('body', 'summary'):
        value = item.get(key)
        if isinstance(value, str) and len(value.encode()) > maximum:
            item[key] = bounded(value, maximum)
            changed = True
    if changed:
        item['content_truncated'] = True
    return changed


def pack_search(results, *, prefix='', budget=16000, json_output=False, formatter=None):
    if not json_output and formatter is None:
        raise ValueError('formatter is required for text output')
    items = deepcopy(results)
    def render():
        if json_output:
            return json.dumps(items, ensure_ascii=False, indent=2) + '\n'
        omitted = len(results) - len(items)
        footer = f'\n{omitted} results omitted; increase budget or read selected sources.\n' if omitted else ''
        return prefix + ''.join(formatter(item) + '\n' for item in items) + footer
    while len(render().encode()) > budget:
        if any(shorten_item(item) for item in reversed(items)):
            continue
        removable = [i for i, item in enumerate(items) if not item.get('requires_reconciliation')]
        if removable:
            items.pop(removable[-1])
        else:
            raise ValueError('Budget too small for required header, core, or conflict evidence; pass --known-core or increase budget')
    return render(), items, len(results) - len(items)

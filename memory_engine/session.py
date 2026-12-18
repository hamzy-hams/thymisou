"""Session role: root (user-opened) or child (spawned by parent agent). See docs/protocol/DELEGATION.md."""
import os

from .brand import env_get

CHILD_VIEW = 'views/child.md'
CHILD_WRITE_REFUSED = ('Child sessions (MYSELF_SESSION_ROLE=child) do not write memory. Report findings and '
                       'memory proposals to the parent agent for verification and recording. Pass --delegated '
                       'only when the parent briefing explicitly authorizes memory writes.')


def session_role():
    return 'child' if env_get('SESSION_ROLE').casefold() == 'child' else 'root'


def is_child():
    return session_role() == 'child'


def parent_label():
    return env_get('PARENT') or 'unknown'


def child_actor(actor=None):
    clean = (actor or os.environ.get('MEMORY_ACTOR') or '').strip() or 'unknown'
    return f'{clean}:child-of:{parent_label()}'

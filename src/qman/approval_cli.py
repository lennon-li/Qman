"""Explicit local operator commands; no claim of authenticated identity."""
import json
from pathlib import Path

from .workflow import Binding, Workflow


MAX_BINDING_BYTES = 64 * 1024


def configure(sub):
    parser = sub.add_parser('approval', help='offline trusted-local proposal/decision ledger')
    actions = parser.add_subparsers(dest='action', required=True)
    for action in ('propose', 'status', 'decide', 'resume', 'recover'):
        command = actions.add_parser(action)
        command.add_argument('request_id')
        if action != 'status':
            command.add_argument('--binding', required=True, help='reviewed immutable binding JSON file')
        if action == 'propose':
            command.add_argument('--expires-at', type=float, required=True, help='absolute UTC Unix timestamp')
        if action == 'decide':
            command.add_argument('--operator', required=True, help='local audit label, NOT authentication')
            command.add_argument('--decision', choices=('approve', 'reject'), required=True)


def execute(store, args, now):
    workflow = Workflow(store)
    if args.action == 'status':
        result = workflow.status(args.request_id, now=now)
    else:
        try:
            with Path(args.binding).open('rb') as document:
                raw = document.read(MAX_BINDING_BYTES + 1)
            if len(raw) > MAX_BINDING_BYTES:
                raise ValueError('binding document too large')
            data = json.loads(raw)
            binding = Binding(**data)
        except (TypeError, UnicodeError, ValueError, RecursionError) as exc:
            raise ValueError('invalid binding document') from exc
        if args.action == 'propose':
            result = workflow.propose(args.request_id, binding, expires_at=args.expires_at, now=now)
        elif args.action == 'decide':
            result = workflow.decide(args.request_id, binding, operator=args.operator,
                                     approve=args.decision == 'approve', now=now)
        else:
            result = workflow.resume(args.request_id, binding, now=now,
                                     recovery=args.action == 'recover')
    return {'mode': 'offline', 'live_integrations': False,
            'operator_boundary': 'trusted_local_cli_not_authenticated', 'approval': result}

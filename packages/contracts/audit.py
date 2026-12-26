"""Public audit wording and filter groups, shared by the API and generated client contracts."""
AUDIT_GROUPS = {'rotas': 'Rotas & sessions', 'config': 'Configuration', 'rules': 'Rules',
    'people': 'Requests & swaps', 'access': 'Access', 'organisation': 'Organisation-wide', 'system': 'System'}
# Events of this group change the whole organisation, whichever department they were made from: every audit reader in
# the organisation finds them (GET /api/audit?group=organisation). Every other event stays in its own department.
ORGANISATION_AUDIT_GROUP = 'organisation'

SYSTEM_ROLE_GRANT_LABELS = {'migration': 'The upgrade', 'setup': 'Installation setup', 'demo': 'Demo setup'}

# Shared status/badge palette tones (aligned with dom.ts Tone / DESIGN.md).
AUDIT_TONES = frozenset({'ok', 'warn', 'err', 'info', 'draft', 'neutral'})

# Prefix: singular, plural, group, colour (shared badge Tone), supported actions. Wording is independent of private payloads.
_KINDS = {
    'workspace': ('rota', 'rotas', 'rotas', 'draft', 'create submit approve publish validate undo redo reopen archive restore delete_draft archive_due designate merge.apply merge.preview baseline.capture baseline.refresh.preview baseline.refresh.apply share rule_adjust target_override resolve_overlap context reconcile_closures input.preview input.use_default input.keep input.use_all_defaults'),
    'shift': ('session', 'sessions', 'rotas', 'draft', 'create update action copy undo_batch'),
    'publication': ('publication', 'publications', 'rotas', 'draft', 'publish change change.undo changes.prepare changes.submit changes.withdraw'),
    'job': ('check', 'checks', 'rotas', 'draft', 'create cancel add_time continue stop_keep_best dismiss attach release'),
    'generation': ('auto-schedule result', 'auto-schedule results', 'rotas', 'draft', 'apply'),
    'generation.sequence': ('auto-schedule sequence', 'auto-schedule sequences', 'rotas', 'draft', 'start'),
    'scheduling': ('auto-schedule run', 'auto-schedule runs', 'rotas', 'draft', 'create'),
    'series': ('recurring session', 'recurring sessions', 'rotas', 'draft', 'expand reconcile occurrence.cancel'),
    'catalogue': ('setting', 'settings', 'config', 'warn', 'create update bulk_update undo_create'),
    'department': ('department setting', 'department settings', 'config', 'warn', 'create settings display display.restore bulk_settings sessions leave_balance_settings'),
    'score': ('score setting', 'score settings', 'config', 'warn', 'settings settings.rollback'),
    'organisation': ('organisation setting', 'organisation settings', 'organisation', 'warn', 'settings create pause reactivate'),
    'feature_flag': ('feature flag', 'feature flags', 'organisation', 'warn', 'update'),
    'feature_rollout': ('feature rollout', 'feature rollouts', 'system', 'neutral', 'update delete'),
    'release_note': ('release note', 'release notes', 'system', 'neutral', 'update'),
    'billing.plan': ('plan', 'plans', 'organisation', 'warn', 'save choose'),
    'billing.subscription': ('subscription', 'subscriptions', 'organisation', 'warn', 'end resume'),
    'branding': ('application branding', 'application branding', 'organisation', 'warn', 'update undo image_upload'),
    'membership': ('rank', 'ranks', 'config', 'warn', 'create end update_dates undo_create bulk_create withdraw restore'),
    'programme_membership': ('programme membership', 'programme memberships', 'config', 'warn', 'withdraw restore'),
    'eligibility': ('eligibility', 'eligibilities', 'config', 'warn', 'create end extend update_dates undo_create bulk_create programme withdraw restore'),
    'grant': ('capability', 'capabilities', 'config', 'warn', 'create revoke restore update_dates undo_create bulk_create'),
    'closure': ('closure', 'closures', 'config', 'warn', 'create update remove'),
    'tag': ('tag', 'tags', 'config', 'warn', 'members member_add member_remove'),
    'date_set': ('date set', 'date sets', 'config', 'warn', 'adjust copy_next_year delete import entry.create entry.update entry.delete'),
    'staff_import': ('staff import', 'staff imports', 'config', 'warn', 'preview apply undo'),
    'import': ('import', 'imports', 'config', 'warn', 'preview apply refresh reference_preview'),
    'reference': ('import', 'imports', 'config', 'warn', 'create'),
    'score_import': ('rota import', 'rota imports', 'rotas', 'draft',
        'upload add_files update_source remove_source restore_source time profile discard restore check decide save'),
    'score_check': ('rota comparison', 'rota comparisons', 'rotas', 'draft',
        'upload update check decide undo save auto benchmark'),
    'ai_provider': ('AI provider', 'AI providers', 'config', 'warn', 'enabled save key delete restore test'),
    'policy': ('rule', 'rules', 'rules', 'info', 'create activate activate_many decline retire retire_pending restore restore_pending restore_proposal group withdraw_approval'),
    'rule': ('rule', 'rules', 'rules', 'info', 'acknowledge unacknowledge migrate_to_catalogue catalogue.check propose'),
    'exception': ('rule exception', 'rule exceptions', 'rules', 'info', 'create create_many approve end undo'),
    'availability': ('absence or leave record', 'absence or leave records', 'people', 'info', 'record retract restore update undo_update undo_create'),
    'availability_pattern': ('weekly availability', 'weekly availability', 'people', 'info', 'propose decide end restore undo'),
    'wish': ('wish', 'wishes', 'people', 'info', 'create update withdraw restore override'),
    'request': ('request', 'requests', 'people', 'info', 'create edit undo_edit decide decide_many withdraw restore undo link_rota'),
    'swap': ('swap', 'swaps', 'people', 'info', 'offer counteroffer accept confirm reject withdraw prepare undo'),
    'person': ('person record', 'person records', 'people', 'info', 'anonymise overtime workload contact.set'),
    'rotation': ('rotation', 'rotations', 'people', 'info', 'plan copy import_reference remove restore request_change swap undo_plan'),
    'timeline': ('rotation', 'rotations', 'people', 'info', 'rotation'),
    'trainee_note': ('trainee note', 'trainee notes', 'people', 'info', 'create update delete restore'),
    'role': ('role', 'roles', 'access', 'neutral', 'grant revoke restore'),
    'identity': ('sign-in identity', 'sign-in identities', 'access', 'neutral', 'bind disable enable link_person'),
    'account': ('account', 'accounts', 'access', 'neutral', 'invite resend reset_link revoke_invite end_sessions end_other_sessions invite_accepted password_reset password_change first_sign_in test_classification'),
    'self_approval': ('self-approval permission', 'self-approval permissions', 'access', 'neutral', 'grant revoke restore'),
    'review_route': ('review route', 'review routes', 'access', 'neutral', 'create update activate retire'),
    'review_delegation': ('review delegation', 'review delegations', 'access', 'neutral', 'create revoke restore'),
    'session': ('device', 'devices', 'access', 'neutral', 'revoke logout'),
    'auth': ('device', 'devices', 'access', 'neutral', 'sign_in sign_out session_revoke'),
    'auth.config': ('sign-in setting', 'sign-in settings', 'access', 'neutral', 'update undo reset anonymise'),
    'calendar_feed': ('calendar link', 'calendar links', 'access', 'neutral', 'create revoke settings'),
    'agent_grant': ('agent access', 'agent access', 'access', 'neutral', 'create refresh reuse revoke replace'),
    'table_view': ('saved view', 'saved views', 'system', 'neutral', 'create update delete set_default set_tabs'),
    'planner_view': ('saved view', 'saved views', 'system', 'neutral', 'create update delete'),
    'notification': ('notification', 'notifications', 'system', 'neutral', 'ack ack_all unack acknowledge policy.update policy.undo preferences.update preferences.undo'),
    'feedback': ('feedback report', 'feedback reports', 'system', 'neutral', 'create update undo export_github screenshot.read'),
    'monitor': ('monitor token', 'monitor tokens', 'system', 'neutral', 'token_changed'),
    'integration': ('GitHub integration', 'GitHub integrations', 'system', 'neutral', 'github.connect github.disconnect github.test'),
    'email': ('email setting', 'email settings', 'system', 'neutral', 'settings microsoft.connect microsoft.disconnect'),
    'event': ('event', 'events', 'people', 'info', 'occurrence.update rsvp'),
    'event_types': ('event type', 'event types', 'config', 'warn', 'import_defaults'),
    'department_content': ('notice', 'notices', 'people', 'info', 'seen remind'),
    'bulk': ('bulk change', 'bulk changes', 'system', 'neutral', 'apply stage staged.drop staged.expire'),
    'issues': ('rota issue', 'rota issues', 'rotas', 'draft', 'resolve'),
    'outbox': ('notification', 'notifications', 'system', 'neutral', 'retry'),
    'draft': ('rota', 'rotas', 'rotas', 'draft', 'swap move'),
    'schedule': ('rota', 'rotas', 'rotas', 'draft', 'export'),
    'planning': ('planning setting', 'planning settings', 'config', 'warn', 'settings settings.rollback'),
    'planning_group': ('planning group', 'planning groups', 'config', 'warn', 'create update rollback'),
    'absence_report': ('absence report', 'absence reports', 'people', 'info', 'settings'),
    'push': ('push subscription', 'push subscriptions', 'access', 'neutral', 'subscribe unsubscribe rotate test'),
    'pwa': ('PWA setting', 'PWA settings', 'system', 'neutral', 'provider.resume system.update'),
}
_VERBS = {
    'edit': 'changed', 'undo_edit': 'undid a change in',
    'export': 'exported',
    'import_reference': 'imported',
    'create': 'added', 'create_many': 'added', 'bulk_create': 'added', 'update': 'changed', 'bulk_update': 'changed',
    'update_dates': 'changed the dates of', 'publish': 'published', 'approve': 'approved', 'submit': 'submitted',
    'validate': 'checked', 'capture': 'captured', 'reject': 'returned', 'retire': 'retired', 'activate': 'activated', 'activate_many': 'activated',
    'propose': 'proposed', 'revoke': 'revoked', 'grant': 'granted', 'disable': 'disabled', 'enable': 'enabled', 'bind': 'bound',
    'link_person': 'changed the linked person of',
    'end': 'ended', 'record': 'recorded', 'cancel': 'closed', 'decide': 'decided', 'decide_many': 'decided', 'action': 'updated',
    'leave_balance_settings': 'updated', 'settings': 'updated', 'bulk_settings': 'updated', 'display': 'updated', 'offer': 'offered', 'counteroffer': 'offered a duty in return for',
    'accept': 'accepted', 'confirm': 'confirmed', 'withdraw': 'withdrew', 'prepare': 'prepared a rota change for',
    'rule_adjust': 'changed a rule for', 'target_override': 'changed a target for',
    'use_default': 'used department defaults in', 'keep': 'kept draft values in', 'use_all_defaults': 'used all department defaults in', 'decline': 'declined', 'delete': 'deleted',
    'undo': 'undid a change in', 'redo': 'redid a change in', 'undo_update': 'undid a change in', 'undo_create': 'undid adding', 'undo_batch': 'undid changes to',
    'apply': 'applied', 'link_rota': 'linked a rota to', 'ack': 'read', 'ack_all': 'read all', 'unack': 'undid reading', 'acknowledge': 'acknowledged',
    'unacknowledge': 'undid acknowledgement of', 'seen': 'read', 'remind': 'sent reminders for', 'expand': 'added sessions from',
    'reconcile': 'updated', 'reconcile_closures': 'reconciled automatic closures for', 'sign_in': 'signed in on', 'sign_out': 'signed out on', 'session_revoke': 'ended',
    'members': 'changed the members of', 'member_add': 'added a member to', 'member_remove': 'removed a member from',
    'restore': 'restored', 'restore_proposal': 'restored the proposal for', 'reopen': 'reopened', 'archive': 'archived', 'delete_draft': 'deleted',
    'retire_pending': 'approved a pending retirement of', 'restore_pending': 'approved a pending restoration of',
    'withdraw_approval': 'withdrew an approval to retire or restore',
    'pause': 'paused', 'reactivate': 'reactivated',
    'reset': 'reset', 'image_upload': 'uploaded an image for',
    'context': 'changed the earlier draft for', 'resolve_overlap': 'resolved overlapping', 'copy': 'copied', 'copy_next_year': 'copied to next year',
    'adjust': 'adjusted', 'import': 'imported', 'preview': 'previewed', 'reference_preview': 'previewed', 'refresh': 'refreshed',
    'reuse': 'detected credential reuse for', 'replace': 'replaced',
    'extend': 'extended', 'retract': 'retracted', 'override': 'overrode', 'anonymise': 'anonymised',
    'set': 'changed contact details for', 'overtime': 'changed overtime for', 'workload': 'changed workload for', 'plan': 'planned', 'remove': 'removed',
    'request_change': 'requested a change to', 'swap': 'swapped', 'undo_plan': 'undid planning', 'rotation': 'changed',
    'test_classification': 'changed the test status of',
    'invite': 'invited', 'resend': 'resent an invitation for', 'reset_link': 'sent a password reset for',
    'revoke_invite': 'revoked an invitation for', 'end_sessions': 'ended sessions for', 'end_other_sessions': 'ended other sessions for',
    'invite_accepted': 'accepted their invitation', 'password_reset': 'reset the password for',
    'password_change': 'changed the password for', 'first_sign_in': 'first signed in to',
    'dismiss': 'dismissed', 'attach': 'attached', 'release': 'released', 'move': 'moved',
    'start': 'started', 'add_time': 'added time to', 'continue': 'continued', 'stop_keep_best': 'stopped and kept the best result from',
    'migrate_to_catalogue': 'converted to the catalogue', 'check': 'checked', 'export_github': 'exported to GitHub',
    'read': 'read', 'token_changed': 'changed', 'connect': 'connected', 'disconnect': 'disconnected', 'test': 'tested',
    'rsvp': 'responded to', 'import_defaults': 'imported defaults for', 'stage': 'staged', 'drop': 'dropped',
    'expire': 'expired', 'resolve': 'resolved', 'retry': 'retried', 'sessions': 'changed session settings for',
    'programme': 'changed programme eligibility for', 'group': 'grouped', 'logout': 'signed out on',
    'set_default': 'changed the default for', 'set_tabs': 'arranged the tabs of',
    'upload': 'uploaded', 'add_files': 'added files to', 'update_source': 'changed a file in',
    'remove_source': 'removed a file from', 'restore_source': 'restored a file in',
    'time': 'changed time for', 'profile': 'changed the provider for', 'discard': 'discarded', 'save': 'saved', 'choose': 'chose',
    'auto': 'started auto-scheduling for', 'benchmark': 'compared',
    'enabled': 'changed AI availability for', 'key': 'replaced the key for',
    'rollback': 'rolled back', 'share': 'shared', 'designate': 'designated', 'archive_due': 'archived',
    'merge': 'merged', 'change': 'changed', 'changes': 'changed', 'submit': 'submitted',
    'withdraw': 'withdrew', 'provider': 'changed', 'system': 'updated', 'subscribe': 'subscribed',
    'unsubscribe': 'unsubscribed', 'rotate': 'rotated', 'resume': 'resumed',
}
AUDIT_ACTION_CATALOGUE = {
    f'{head}.{action}': {'noun': noun, 'plural': plural, 'group': group, 'colour': colour,
        'verb': 'started' if head == 'job' and action == 'create' else _VERBS[action.split('.')[-1]]}
    for head, (noun, plural, group, colour, actions) in _KINDS.items() for action in actions.split()
}
AUDIT_ACTION_CATALOGUE['department.score_check_refused'] = {
    'noun': 'score-check enablement', 'plural': 'score-check enablement',
    'group': 'access', 'colour': 'err', 'verb': 'was refused',
}
AUDIT_ACTION_CATALOGUE['person.organisation_read'] = {
    'noun': 'organisation people catalogue', 'plural': 'organisation people catalogues',
    'group': 'access', 'colour': 'neutral', 'verb': 'read',
}
AUDIT_ACTION_CATALOGUE['command.refused'] = {
    'noun': 'Refused changes', 'plural': 'Refused changes',
    'group': 'access', 'colour': 'err', 'verb': 'was refused a change',
}
# One action of a kind can reach further than the rest of it. Removing a person's sign-in stays with their department.
for _action in ('department.create', 'auth.config.update', 'auth.config.undo', 'auth.config.reset'):
    AUDIT_ACTION_CATALOGUE[_action]['group'] = ORGANISATION_AUDIT_GROUP
# The plans on offer belong to the installation, not to the organisation whose log holds the entry.
AUDIT_ACTION_CATALOGUE['billing.plan.save']['group'] = 'system'
for _action in ('organisation.create', 'organisation.pause', 'organisation.reactivate'):
    AUDIT_ACTION_CATALOGUE[_action] |= {'noun': 'organisation', 'plural': 'organisations'}
_INVALID_AUDIT_TONES = {
    action: meta['colour'] for action, meta in AUDIT_ACTION_CATALOGUE.items() if meta['colour'] not in AUDIT_TONES
}
if _INVALID_AUDIT_TONES:
    raise ValueError(f"Audit actions use tones outside AUDIT_TONES: {_INVALID_AUDIT_TONES}")

# Verbs that record reads, read receipts, exports, previews, connection tests or routine sign-in/out activity
# rather than modifications to department records. Derived from AUDIT_ACTION_CATALOGUE so new read-only actions
# are excluded automatically from change-only feeds such as Home's Recent changes.
NON_CHANGE_AUDIT_VERBS = frozenset({
    'signed in on', 'signed out on', 'read', 'read all', 'undid reading', 'previewed', 'tested', 'exported',
})
# Actions whose verb is shared with real state changes ('acknowledged' with rule.acknowledge; 'ended' with
# membership.end) yet themselves record only a personal read acknowledgement or session revocation.
_EXTRA_NON_CHANGE_AUDIT_ACTIONS = frozenset({'auth.session_revoke', 'notification.acknowledge'})
NON_CHANGE_AUDIT_ACTIONS = tuple(sorted(
    {action for action, meta in AUDIT_ACTION_CATALOGUE.items() if meta['verb'] in NON_CHANGE_AUDIT_VERBS}
    | _EXTRA_NON_CHANGE_AUDIT_ACTIONS
))

AUDIT_GROUP_ACTIONS = {group: tuple(sorted(action for action, meta in AUDIT_ACTION_CATALOGUE.items()
                                           if meta['group'] == group)) for group in AUDIT_GROUPS}


def audit_summary(action, count=1, subject=None):
    """The one sentence an audit entry shows after its actor (screen, search and CSV): "added a rank: <subject>"."""
    entry = AUDIT_ACTION_CATALOGUE.get(action)
    if entry is None:
        words = action.replace('.', ' ').replace('_', ' ')
    elif action == 'command.refused':
        words = entry['verb'] if count == 1 else f"was refused {count} changes"
    elif subject and entry['noun'] == 'rule':
        return f"{entry['verb']} {subject}"
    elif count > 1:
        words = f"{entry['verb']} {count} {entry['plural']}"
    else:
        words = f"{entry['verb']} {'an' if entry['noun'][:1].lower() in 'aeiou' else 'a'} {entry['noun']}"
    return words + (f": {subject}" if subject else '')


def summary_actions(text):
    """Actions whose own sentence contains this text ("rank" finds "added a rank" and "ended a rank")."""
    needle = (text or '').strip().lower()
    return sorted(action for action in AUDIT_ACTION_CATALOGUE if needle and needle in audit_summary(action).lower())

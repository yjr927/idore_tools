"""Share the existing daily production slots with Matthew + Lumen duets."""
from scripts.generation_policy import duo_cast, load_generation_policy
from scripts.pipeline_state import PipelineError
from scripts.trend_quality import eligible_trend, participant_count
from scripts.duo_motion_windows import MOTION_REVISION, RETRYABLE

METHOD = 'duo_motion'
REVISION_RETRYABLE = RETRYABLE | {'duo_no_clear_window'}
ACTIVE = {'agent_planning', 'plan_ready', 'preparing_motion', 'rendering_clay',
          'analyzing_wardrobe', 'generating_wardrobe', 'wardrobe_ready', 'generating_video', 'rendering_sequence'}
PREPAID_MOTION_FAILURES = frozenset({
    'duo_no_clear_window', 'duo_performer_tracking_lost', 'body_tracking_insufficient',
    'duo_identity_ambiguous', 'duo_initial_sides_ambiguous', 'duo_extra_performer_detected',
    'duo_requires_two_observed_tracks', 'duo_performer_motion_missing',
    'duo_duplicate_motion_tracks', 'source_video_too_short',
})


def wardrobe_payment_reserved(row):
    state = row.get('wardrobe_state') or {}
    if row.get('wardrobe_reserved_at'):
        return True
    if not isinstance(state, dict):
        return True  # A malformed ledger is not proof that nothing was charged.
    analysis, images = state.get('analysis') or {}, state.get('images') or {}
    if not isinstance(analysis, dict) or not isinstance(images, dict):
        return True
    return bool(analysis.get('reserved_at') or any(
        not isinstance(image, dict) or image.get('reserved_at') for image in images.values()))


def motion_failed_before_payment(row):
    """A finalized source-quality rejection may yield its slot, never its source."""
    return (row.get('generation_method') == METHOD and row.get('status') == 'needs_attention'
            and row.get('stage') in ('motion', 'wardrobe') and row.get('error_code') in PREPAID_MOTION_FAILURES
            and not wardrobe_payment_reserved(row)
            and not any(row.get(k) for k in ('plan_reserved_at', 'agent_plan', 'submission_reserved',
                                             'remote_id', 'video_path', 'archive_claim')))


def blocks_duo_slot(row):
    if row.get('generation_method') == METHOD:
        return not motion_failed_before_payment(row)
    if (row.get('status') == 'needs_attention' and row.get('error_code') == 'no_fit'
            and not wardrobe_payment_reserved(row)
            and not any(row.get(k) for k in ('remote_id', 'submission_reserved', 'video_path', 'archive_claim'))):
        return False
    return (row.get('status') in ACTIVE | {'generating_styles', 'needs_attention'}
            or wardrobe_payment_reserved(row)
            or any(row.get(k) for k in ('plan_reserved_at', 'agent_plan', 'submission_reserved',
                                        'remote_id', 'video_path', 'archive_claim')))


def slot_has_archived_film(films, slot):
    return any(f.get('sequence_slot') == slot and f.get('kind') == 'character' and f.get('video_path')
               and not f.get('hidden') and not f.get('superseded_by') for f in films)


def duo_sources(discovery, films, rows):
    used = {f.get('source_id') or f.get('trend_id') for f in films if not f.get('hidden')}
    used.update(r.get('source_id') or r.get('trend_id') for r in rows
                if r.get('generation_method') == METHOD or r.get('plan_reserved_at')
                or wardrobe_payment_reserved(r)
                or r.get('submission_reserved') or r.get('remote_id') or r.get('video_path'))
    return sorted((s for s in discovery.get('videos', []) if s.get('id') not in used
                   and participant_count(s) == 2 and s.get('kind') == 'hands' and eligible_trend(s)),
                  key=lambda s: (s.get('last_seen_at', ''), s.get('id', '')), reverse=True)


def pending_duo(document, films=()):
    rows = document.get('items', [])
    for row in rows:
        if row.get('generation_method') != METHOD or row.get('video_path'):
            continue
        if row.get('status') in ACTIVE:
            return row
        if (row.get('status') != 'needs_attention' or row.get('error_code') not in REVISION_RETRYABLE
                or row.get('motion_revision') == MOTION_REVISION
                or row.get('stage') not in (None, 'motion', 'wardrobe')
                or wardrobe_payment_reserved(row)
                or any(row.get(k) for k in ('remote_id', 'submission_reserved', 'plan_reserved_at', 'agent_plan', 'archive_claim'))):
            continue
        # An algorithm upgrade may retry an old source only while its slot has
        # not been taken by a replacement. Existing paid remotes use ACTIVE above.
        slot = row.get('sequence_slot')
        if slot and (slot_has_archived_film(films, slot)
                or any(other is not row and other.get('sequence_slot') == slot and blocks_duo_slot(other)
                       for other in rows)):
            continue
        return row
    return None


def has_duo_inputs(document, catalog, discovery, site, films, at):
    from scripts.run_agent_motion import next_slot
    if load_generation_policy(site)['duo_generation_status'] != 'enabled':
        return False
    try:
        duo_cast(catalog, site)
    except PipelineError:
        return False
    pending = pending_duo(document, films)
    if pending:
        return bool(pending.get('remote_id') or next_slot(at, films, [r for r in document.get('items', []) if r is not pending]))
    return bool(next_slot(at, films, document.get('items', []))
                and duo_sources(discovery, films, document.get('items', [])))


def produce_due(document, catalog, discovery, site, run_id, save, clock, producer=None):
    from scripts.run_agent_motion import next_slot
    from scripts.run_pipeline import read
    from scripts.duo_generation import produce_duo
    if load_generation_policy(site)['duo_generation_status'] != 'enabled':
        return 0
    try:
        cast = duo_cast(catalog, site)
    except PipelineError:
        return 0
    count = 0
    attempted = set()
    for _ in range(3):
        gallery = read(site / 'data/creations.json', {'items': []})['items']
        pending = pending_duo(document, gallery)
        if pending and not pending.get('remote_id') and not next_slot(
                clock(), gallery, [r for r in document.get('items', []) if r is not pending], attempted):
            break
        slot = pending.get('sequence_slot') if pending else next_slot(clock(), gallery, document.get('items', []), attempted)
        if not slot or slot in attempted:
            break
        # Do not take over a solo request which already reserved a paid action.
        if not pending and any(r.get('sequence_slot') == slot and r.get('generation_method') != METHOD
                               and (r.get('plan_reserved_at') or r.get('submission_reserved') or r.get('remote_id')
                                    or wardrobe_payment_reserved(r))
                               and not (r.get('error_code') == 'no_fit' and r.get('status') == 'needs_attention'
                                        and not r.get('remote_id') and not r.get('submission_reserved')
                                        and not wardrobe_payment_reserved(r))
                               for r in document.get('items', [])):
            break
        attempted.add(slot)
        if pending:
            source = (pending.get('source_snapshot') if pending.get('remote_id') else
                      next((s for s in discovery.get('videos', []) if s.get('id') == pending.get('source_id')), None))
        else:
            choices = duo_sources(discovery, gallery, document.get('items', []))
            source = choices[0] if choices else None
        if source is None:
            break
        row = (producer or produce_duo)(document, source, cast, site, run_id, save, slot)
        if row.get('video_path') and row.get('status') == 'pending_review':
            count += 1
        else:
            break
    return count

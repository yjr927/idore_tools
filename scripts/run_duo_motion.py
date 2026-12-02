"""Share the existing daily production slots with Matthew + Lumen duets."""
from scripts.generation_policy import duo_cast, load_generation_policy
from scripts.pipeline_state import PipelineError
from scripts.trend_quality import eligible_trend, participant_count
from scripts.duo_motion_windows import MOTION_REVISION, RETRYABLE

METHOD = 'duo_motion'
ACTIVE = {'agent_planning', 'plan_ready', 'preparing_motion', 'rendering_clay',
          'generating_video', 'rendering_sequence'}


def duo_sources(discovery, films, rows):
    used = {f.get('source_id') or f.get('trend_id') for f in films if not f.get('hidden')}
    used.update(r.get('source_id') or r.get('trend_id') for r in rows
                if r.get('generation_method') == METHOD or r.get('plan_reserved_at')
                or r.get('submission_reserved') or r.get('remote_id') or r.get('video_path'))
    return sorted((s for s in discovery.get('videos', []) if s.get('id') not in used
                   and participant_count(s) == 2 and s.get('kind') == 'hands' and eligible_trend(s)),
                  key=lambda s: (s.get('last_seen_at', ''), s.get('id', '')), reverse=True)


def pending_duo(document):
    return next((r for r in document.get('items', []) if r.get('generation_method') == METHOD
                 and not r.get('video_path') and (r.get('status') in ACTIVE or
                     r.get('status') == 'needs_attention' and r.get('error_code') in RETRYABLE
                     and r.get('motion_revision') != MOTION_REVISION
                     and not any(r.get(k) for k in ('remote_id', 'submission_reserved', 'plan_reserved_at', 'agent_plan')))), None)


def has_duo_inputs(document, catalog, discovery, site, films, at):
    from scripts.run_agent_motion import next_slot
    if load_generation_policy(site)['duo_generation_status'] != 'enabled':
        return False
    try:
        duo_cast(catalog, site)
    except PipelineError:
        return False
    pending = pending_duo(document)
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
        pending = pending_duo(document)
        if pending and not pending.get('remote_id') and not next_slot(
                clock(), gallery, [r for r in document.get('items', []) if r is not pending], attempted):
            break
        slot = pending.get('sequence_slot') if pending else next_slot(clock(), gallery, document.get('items', []), attempted)
        if not slot or slot in attempted:
            break
        # Do not take over a solo request which already reserved a paid action.
        if not pending and any(r.get('sequence_slot') == slot and r.get('generation_method') != METHOD
                               and (r.get('plan_reserved_at') or r.get('submission_reserved') or r.get('remote_id'))
                               and not (r.get('error_code') == 'no_fit' and r.get('status') == 'needs_attention'
                                        and not r.get('remote_id') and not r.get('submission_reserved'))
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

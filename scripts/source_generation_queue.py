"""One durable generation job per accepted TikTok original, without daily slots."""
from __future__ import annotations

import copy
import re

from scripts.pipeline_state import PipelineError, now
from scripts.trend_quality import PublicPageError, canonical_video, eligible_trend, participant_count

SOURCE_ID = re.compile(r'tiktok-([0-9]{10,25})\Z')
COMMIT = re.compile(r'[a-f0-9]{40}\Z')
METHODS = {'agent_motion', 'duo_motion', 'character_remake', 'named_reference_motion'}
UNCERTAIN = {'submission_uncertain', 'styles_uncertain', 'copy_submission_uncertain',
             'planner_accept_unavailable', 'cloud_step_failed', 'checkpoint_unconfirmed'}
WARDROBE_FAILURES = {
    'wardrobe_cloud_only', 'wardrobe_missing_key', 'wardrobe_retry_blocked', 'wardrobe_existing_video',
    'wardrobe_binding_changed', 'wardrobe_material_required', 'wardrobe_source_unavailable',
    'wardrobe_analysis_incomplete', 'wardrobe_invalid_output', 'wardrobe_submission_uncertain',
    'wardrobe_integrity_failed', 'wardrobe_publish_failed', 'wardrobe_not_ready', 'wardrobe_auth',
    'wardrobe_insufficient_quota', 'wardrobe_rate_limited', 'wardrobe_provider_error',
}
KNOWN_FAILURES = {
    'no_fit', 'invalid_plan', 'invalid_output', 'auth', 'insufficient_quota', 'rate_limited',
    'missing_model', 'missing_key', 'missing_openrouter_key', 'material_required',
    'duo_material_required', 'character_policy_mismatch', 'invalid_generation_policy',
    'video_preflight_failed', 'video_failed', 'styles_failed', 'missing_style_configuration',
    'clay_integrity_failed', 'media_integrity_failed', 'invalid_video', 'source_mismatch',
    'duo_source_required', 'stale_plan', 'plan_outdated', 'motion_attempt_finalized', 'planner_contract_mismatch',
    'solo_no_clear_window',
} | WARDROBE_FAILURES | (UNCERTAIN - {'cloud_step_failed', 'checkpoint_unconfirmed'})
SNAPSHOT_FIELDS = ('id', 'url', 'title', 'source_kind', 'original_watched', 'participant_count',
    'checks', 'kind', 'motion_summary', 'recreation_notes', 'related_videos', 'material_group',
    'material_classification', 'transformation', 'first_seen_at', 'last_seen_at', 'observations',
    'metrics', 'metric_display')


def source_ids(row):
    return {row.get(k) for k in ('source_id', 'trend_id') if isinstance(row.get(k), str) and SOURCE_ID.fullmatch(row[k])}


def source_id(row):
    values = source_ids(row)
    return next(iter(values)) if len(values) == 1 else None


def wardrobe_paid(row):
    if row.get('wardrobe_reserved_at'):
        return True
    state = row.get('wardrobe_state')
    if not isinstance(state, dict):
        return False
    analysis, images = state.get('analysis'), state.get('images')
    return (isinstance(analysis, dict) and bool(analysis.get('reserved_at'))
            or isinstance(images, dict) and any(isinstance(image, dict) and image.get('reserved_at') for image in images.values()))


def paid_binding(row):
    return wardrobe_paid(row) or any(row.get(k) for k in ('remote_id', 'plan_reserved_at', 'submission_reserved', 'agent_plan'))


def accepted(source):
    if not isinstance(source, dict) or not SOURCE_ID.fullmatch(str(source.get('id', ''))):
        return False
    try:
        _, _, ident = canonical_video(source.get('url'))
    except (ValueError, PublicPageError):
        return False
    return source['id'] == 'tiktok-' + ident and eligible_trend(source)


def bound_rows(document, ident):
    return [r for r in document.get('items', []) if ident in source_ids(r)
            and (r.get('generation_method') in METHODS or paid_binding(r) or r.get('video_path'))]


def binding(document, ident):
    rows = bound_rows(document, ident)
    if any(source_id(r) != ident for r in rows):
        return None, True
    complete = [r for r in rows if r.get('video_path')]
    if complete:
        return complete[0], False
    paid = [r for r in rows if paid_binding(r)]
    if len(paid) == 1:
        return paid[0], False
    if len(rows) == 1:
        return rows[0], False
    return None, len(rows) > 1


def finished_film(films, ident):
    matches = [f for f in films if source_id(f) == ident and f.get('kind') == 'character'
               and isinstance(f.get('sha256'), str) and re.fullmatch(r'[a-f0-9]{64}', f['sha256'])
               and f.get('video_path') == 'generated/video-' + f['sha256'][:24] + '.mp4']
    # Hidden older versions still consume this source; hiding is not permission
    # to charge for another generation. Prefer the currently visible version.
    return next((f for f in matches if not f.get('hidden') and not f.get('superseded_by')), matches[0] if matches else None)


def _source_for(job, discovery):
    return next((s for s in discovery.get('videos', []) if s.get('id') == job['source_id']), job.get('source_snapshot', {}))


def sync_source_queue(document, discovery, films, save):
    """Enroll all accepted originals before work; adopt existing outcomes by source."""
    before = copy.deepcopy(document.get('source_queue', []))
    jobs = document.setdefault('source_queue', [])
    if (not isinstance(jobs, list) or any(not isinstance(j, dict) or not SOURCE_ID.fullmatch(str(j.get('source_id', '')))
                                        or j.get('id') != 'source-' + j['source_id'][7:] for j in jobs)
            or len({j['source_id'] for j in jobs}) != len(jobs)):
        raise PipelineError('invalid_source_queue', '原片队列存在重复或无效记录，未提交生成。')
    by_id = {j['source_id']: j for j in jobs}
    inputs = {s['id']: s for s in discovery.get('videos', []) if accepted(s)}
    for row in document.get('items', []):
        ident = source_id(row)
        if ident and ident not in inputs and (row.get('remote_id') or row.get('video_path') or wardrobe_paid(row)
                or row.get('generation_method') in METHODS and accepted(row.get('source_snapshot'))):
            inputs[ident] = row.get('source_snapshot') or {'id': ident, 'url': row.get('source_url', ''),
                'title': row.get('source_title', ''), 'participant_count': 2 if row.get('generation_method') == 'duo_motion' else 1}
    added = 0
    for ident, source in inputs.items():
        if ident in by_id:
            continue
        count = participant_count(source) or source.get('participant_count')
        count = 2 if count == 2 else 1
        stamp = now()
        job = {'id': 'source-' + ident[7:], 'source_id': ident, 'source_url': source.get('url', ''),
            'source_title': str(source.get('title', ''))[:200], 'participant_count': count,
            'character': 'Matthew + Lumen' if count == 2 else 'Matthew',
            'production_method': 'duo_motion' if count == 2 else 'agent_motion',
            'production_item_id': ('duo-source-' + ident[7:] + '-' + ident[7:] if count == 2 else 'agent-source-' + ident[7:]),
            'source_snapshot': {k: copy.deepcopy(source[k]) for k in SNAPSHOT_FIELDS if k in source},
            'first_collected_at': source.get('first_seen_at') or source.get('last_seen_at') or stamp,
            'last_source_observed_at': source.get('last_seen_at'), 'created_at': stamp, 'updated_at': stamp,
            'status': 'queued', 'message': '原片已进入制作队列。', 'error_code': ''}
        jobs.append(job)
        by_id[ident] = job
        added += 1
    for job in jobs:
        previous = copy.deepcopy(job)
        current = _source_for(job, discovery)
        if current.get('last_seen_at'):
            job['last_source_observed_at'] = current['last_seen_at']
        row, conflict = binding(document, job['source_id'])
        film = finished_film(films, job['source_id'])
        if conflict and not film:
            job.update(status='needs_attention', error_code='source_binding_conflict', message='同一原片有多个未结束的制作记录，请先核对。')
        elif film or row and row.get('video_path'):
            result = film or row
            if row:
                job['production_item_id'] = row['id']
            job.update(status='pending_review', message='这条原片的成片已保存，不会重复生成。', error_code='')
            for key in ('video_path', 'poster_path', 'sha256', 'generated_at'):
                if result.get(key):
                    job[key] = result[key]
        elif row:
            job.update(production_item_id=row['id'], production_method=row.get('generation_method'),
                       character=row.get('character') or job['character'], status=row.get('status', 'queued'),
                       message=row.get('message', ''), error_code=row.get('error_code', ''))
            if not row.get('remote_id') and (row.get('submission_reserved') or row.get('plan_reserved_at') and not row.get('agent_plan')):
                job.update(status='needs_attention', error_code=row.get('error_code') or 'submission_uncertain',
                           message=row.get('message') or '已有付费请求尚无可恢复结果，未重复提交。')
        elif job.get('status') in ('processing', 'running'):
            job.update(status='queued', message='等待恢复尚未提交的原片任务。', error_code='')
        if job != previous:
            job['updated_at'] = now()
    if jobs != before:
        save(document)
    return {'added': added, 'total': len(jobs), 'completed': sum(bool(j.get('video_path')) for j in jobs)}


def runnable(job, row, discovery):
    if job.get('video_path') or job.get('error_code') == 'source_binding_conflict':
        return False
    if row:
        if row.get('remote_id'):
            return row.get('error_code') != 'video_failed'
        if row.get('status') in ('needs_attention', 'rejected', 'cancelled'):
            return False
        if row.get('submission_reserved') or row.get('plan_reserved_at') and not row.get('agent_plan'):
            return False
        source = (row.get('source_snapshot') if wardrobe_paid(row) or row.get('agent_plan') else None) or _source_for(job, discovery)
        return row.get('generation_method') in ('agent_motion', 'duo_motion') and accepted(source)
    return job.get('status') in ('queued', 'waiting_material', 'waiting_source') and accepted(_source_for(job, discovery))


def has_source_work(document, catalog, discovery, site, films=None):
    from scripts.run_pipeline import read
    pending = copy.deepcopy(document)
    films = read(site / 'data/creations.json', {'items': []})['items'] if films is None else films
    sync_source_queue(pending, discovery, films, lambda _: None)
    return any(runnable(job, binding(pending, job['source_id'])[0], discovery) for job in pending['source_queue'])


def run_source_queue(document, catalog, discovery, site, run_id, save, *, solo_producer=None, duo_producer=None):
    """Run each original independently; existing paid requests only resume their binding."""
    from scripts.run_pipeline import read
    from scripts.run_agent_motion import produce as produce_solo
    from scripts.duo_generation import produce_duo
    from scripts.generation_policy import duo_cast
    from scripts.run_duo_motion import PREPAID_MOTION_FAILURES
    from scripts.extract_motion_pose import ExtractionError
    from scripts.agent_film_planner import FilmPlanError
    last_saved = None
    save_failed = False

    def durable_save(current):
        nonlocal last_saved, save_failed
        try:
            commit = save(current)
            if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
                raise PipelineError('checkpoint_unconfirmed', '原片队列尚未确认保存到云端，未继续提交生成。')
        except Exception:
            save_failed = True
            raise
        last_saved = copy.deepcopy(current.get('items', []))
        return commit

    films = lambda: read(site / 'data/creations.json', {'items': []})['items']
    sync_source_queue(document, discovery, films(), durable_save)
    completed_before = {j['source_id'] for j in document['source_queue'] if j.get('video_path')}
    jobs = sorted(list(document['source_queue']), key=lambda j: (not bool((binding(document, j['source_id'])[0] or {}).get('remote_id')),
                                                              j.get('first_collected_at') or '', j['source_id']))
    for job in jobs:
        row, conflict = binding(document, job['source_id'])
        if conflict or not runnable(job, row, discovery):
            continue
        frozen_source = bool(row and (row.get('remote_id') or row.get('agent_plan') or wardrobe_paid(row)))
        source = (row.get('source_snapshot') if frozen_source else None) or _source_for(job, discovery)
        is_duo = (row.get('generation_method') == 'duo_motion') if row else job['participant_count'] == 2
        if row and row.get('generation_method') not in ('agent_motion', 'duo_motion', 'named_reference_motion'):
            job.update(status='needs_attention', error_code='unsupported_existing_method', message='已有同源任务需要按原生成路径恢复，未重复提交。', updated_at=now())
            durable_save(document)
            continue
        cast = None
        if is_duo:
            try:
                cast = duo_cast(catalog, site)
            except PipelineError as exc:
                job.update(status='waiting_material', error_code=exc.code, message=exc.message, updated_at=now())
                durable_save(document)
                continue
        slot = row.get('sequence_slot') if row else 'source-' + job['source_id'][7:]
        request_id = row['id'] if row else job['production_item_id']
        job.update(status='processing', message='正在处理这条原片。', error_code='', updated_at=now())
        durable_save(document)
        working_discovery = copy.deepcopy(discovery)
        if frozen_source:
            working_discovery['videos'] = [s for s in working_discovery.get('videos', []) if s.get('id') != job['source_id']]
            working_discovery['videos'].append(copy.deepcopy(source))
        elif not any(s.get('id') == job['source_id'] for s in working_discovery.get('videos', [])):
            working_discovery.setdefault('videos', []).append(copy.deepcopy(source))
        try:
            if is_duo:
                (duo_producer or produce_duo)(document, source, cast, site, run_id, durable_save, slot)
            else:
                (solo_producer or produce_solo)(document, catalog, working_discovery, site, run_id, slot, durable_save,
                    target_source_id=job['source_id'], request_id=request_id)
        except Exception as exc:
            failed, ambiguous = binding(document, job['source_id'])
            code = getattr(exc, 'code', None) or getattr(exc, 'reason', None)
            known = isinstance(exc, (PipelineError, ExtractionError, FilmPlanError)) and code in KNOWN_FAILURES | PREPAID_MOTION_FAILURES
            if (save_failed or not known or ambiguous or not failed or failed not in (last_saved or [])
                    or failed.get('status') != 'needs_attention' or failed.get('error_code') != code):
                raise
        if save_failed:
            raise PipelineError('checkpoint_unconfirmed', '本轮保存曾失败，已停止后续提交。')
        bound, ambiguous = binding(document, job['source_id'])
        if ambiguous or not bound:
            raise PipelineError('missing_production_checkpoint', '制作任务未留下唯一的原片绑定，已停止后续提交。')
        sync_source_queue(document, discovery, films(), durable_save)
        code = bound.get('error_code')
        if bound.get('status') == 'needs_attention' and code not in KNOWN_FAILURES | PREPAID_MOTION_FAILURES:
            raise PipelineError(code or 'unknown_production_failure', '原片任务结果尚未确认，已停止后续提交。')
    return sum(j['source_id'] not in completed_before and bool(j.get('video_path')) for j in document['source_queue'])

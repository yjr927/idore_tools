#!/usr/bin/env python3
"""Re-edit one existing Matthew provider result; the network boundary is GET-only."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.archive_generated_videos import merge, probe
from scripts.pipeline_state import PipelineError, now, touch
from scripts.run_pipeline import REPOSITORY, SITE, STATE, checkpoint, read
from video_service import BASE, VideoError, VideoService, _transport

REQUEST_PATH = 'data/matthew-subtitle-free-request.json'
REQUEST_ID = 'matthew-no-subtitles-20261202'
ROW_ID = 'remake-matthew-bizzyboom-20261201'
OLD_ID = 'video-ad14d69a54d6f8eba3606066'
OLD_SHA = 'ad14d69a54d6f8eba360606645bca6688565277ce8212cd35113b246359e8753'
REMOTE_ID = 'gen-vid-1796181452-H8bDeWTrKIaz65GVtwXH'
MODEL = 'bytedance/seedance-2.5'
PHOTO_ID = 'material-1c7c4c0ab1c82e5b44bd8b6d'
PHOTO_SHA = '548abd02a742d94571702a9573179eacd83b2f220f84f5dd68db7c39f98c12b1'
MAX_OUTPUT = 16 * 1024 * 1024
MAX_ORIGINAL = 90 * 1024 * 1024
EXPECTED_REQUEST = {'schema_version': 1, 'request_id': REQUEST_ID,
                    'source_film_id': OLD_ID, 'remote_id': REMOTE_ID,
                    'action': 'reedit_without_subtitles'}


def require(test, code='recovery_binding_changed'):
    if not test:
        raise PipelineError(code, '本次无字幕修订的原作品或恢复记录不一致，未调用生成接口。')


def verified_media(site, relative, digest, maximum=MAX_OUTPUT):
    require(isinstance(digest, str) and re.fullmatch(r'[a-f0-9]{64}', digest)
            and relative == 'generated/video-' + digest[:24] + '.mp4', 'media_integrity_failed')
    path = site / relative
    require(path.is_file() and not path.is_symlink() and not path.parent.is_symlink()
            and 24 <= path.stat().st_size <= maximum, 'media_integrity_failed')
    raw = path.read_bytes()
    require(raw[4:8] == b'ftyp' and hashlib.sha256(raw).hexdigest() == digest, 'media_integrity_failed')
    return path


class ReadOnlyVideoTransport:
    """Even a mistaken service call cannot POST or read a different task."""
    def __init__(self, transport=None):
        self.transport = transport or _transport

    def __call__(self, request, *, timeout, max_bytes):
        allowed = {BASE + '/videos/' + REMOTE_ID, BASE + '/videos/' + REMOTE_ID + '/content'}
        if request.get_method() != 'GET' or request.full_url not in allowed or request.data is not None:
            raise VideoError('This recovery only reads the fixed existing video task.', 400)
        return self.transport(request, timeout=timeout, max_bytes=max_bytes)


def recover_original(directory, *, request_fn=None):
    service = VideoService(directory, request_fn=ReadOnlyVideoTransport(request_fn))
    try:
        job = service.recover(REMOTE_ID, MODEL)
        job = service.refresh(job['id'])
        if job.get('status') != 'completed':
            raise PipelineError('original_not_available', '原远端视频尚未完成或已过期；没有提交新的生成。')
        service.download(job['id'])
    except VideoError as exc:
        code = ('original_not_available' if exc.status in (404, 410) else
                'recovery_auth_failed' if exc.status in (401, 403) else 'recovery_read_failed')
        raise PipelineError(code, '原视频读取失败，旧版保持不变，没有提交新的生成。') from None
    path = directory / 'generated' / (job['id'] + '.mp4')
    require(path.is_file() and not path.is_symlink() and 24 <= path.stat().st_size <= MAX_ORIGINAL,
            'media_integrity_failed')
    return path


def edit_without_text(source, destination):
    duration, _, _ = probe(source)
    require(5.5 <= duration <= 6.5, 'unexpected_original_duration')
    # A video-only graph: no drawtext, subtitle stream, overlay image or metadata.
    subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
        '-i', str(source), '-map', '0:v:0', '-an', '-sn', '-dn', '-map_metadata', '-1',
        '-vf', 'fps=30,scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,'
               'setsar=1,tpad=stop_mode=clone:stop_duration=0.5,trim=duration=6,setpts=PTS-STARTPTS,format=yuv420p',
        '-t', '6', '-c:v', 'libx264', '-preset', 'fast', '-crf', '21', '-maxrate', '5M',
        '-bufsize', '8M', '-threads', '2', '-movflags', '+faststart', str(destination)],
        check=True, capture_output=True, timeout=180)
    duration, resolution, aspect = probe(destination)
    require(5.98 <= duration <= 6.05 and resolution == '720p' and aspect == '9:16'
            and 24 <= destination.stat().st_size < MAX_OUTPUT, 'invalid_clean_edit')


def clear_overlays(value):
    result = copy.deepcopy(value)
    if isinstance(result, dict):
        for shot in result.get('shots', []):
            if isinstance(shot, dict):
                shot['overlay'] = ''
    return result


def recover(document, request, site, run_id, save, *, downloader=None, editor=None, archiver=None):
    require(request == EXPECTED_REQUEST and type(request.get('schema_version')) is int,
            'invalid_recovery_request')
    require(isinstance(run_id, str) and run_id.isdigit(), 'invalid_recovery_request')
    rows = [r for r in document.get('items', []) if r.get('id') == ROW_ID]
    require(len(rows) == 1)
    row = rows[0]
    catalog_path = site / 'data/creations.json'
    catalog = read(catalog_path)
    require(isinstance(catalog, dict) and catalog.get('schema_version') == 1
            and isinstance(catalog.get('items'), list))
    old_matches = [f for f in catalog['items'] if f.get('id') == OLD_ID]
    require(len(old_matches) == 1)
    old = old_matches[0]
    require(old.get('sha256') == OLD_SHA and old.get('character') == 'Matthew'
            and old.get('generation_method') == 'character_remake' and old.get('model') == MODEL
            and old.get('source_photo_ids') == [PHOTO_ID] and old.get('source_photo_sha256') == [PHOTO_SHA])
    verified_media(site, old.get('video_path'), OLD_SHA)
    require(row.get('remote_id') == REMOTE_ID and row.get('model') == MODEL
            and row.get('character') == 'Matthew' and row.get('character_id') == PHOTO_ID
            and row.get('source_photo_sha256') == [PHOTO_SHA]
            and row.get('generation_method') == 'character_remake')
    completed = row.get('subtitle_recovery')
    if completed:
        require(completed.get('request_id') == REQUEST_ID and completed.get('remote_id') == REMOTE_ID)
        matches = [f for f in catalog['items'] if f.get('sha256') == row.get('sha256')]
        require(len(matches) == 1 and old.get('hidden') is True and old.get('superseded_by') == matches[0]['id']
                and matches[0].get('supersedes') == OLD_ID and matches[0].get('subtitles') is False)
        verified_media(site, row.get('video_path'), row.get('sha256'))
        return {'changed': False, 'sha256': row['sha256'], 'video_path': row['video_path']}
    require(row.get('sha256') == OLD_SHA and row.get('video_path') == old['video_path']
            and not old.get('hidden') and not old.get('superseded_by')
            and not row.get('upload_reserved') and row.get('status') != 'draft_sent')
    with tempfile.TemporaryDirectory(prefix='matthew-caption-free-') as temporary:
        scratch = Path(temporary)
        original = (downloader or recover_original)(scratch / 'provider')
        require(original.is_file() and not original.is_symlink()
                and 24 <= original.stat().st_size <= MAX_ORIGINAL, 'media_integrity_failed')
        source_bytes = original.read_bytes()
        require(source_bytes[4:8] == b'ftyp', 'media_integrity_failed')
        source_sha = hashlib.sha256(source_bytes).hexdigest()
        require(source_sha != OLD_SHA, 'provider_returned_edited_video')
        final = scratch / 'caption-free.mp4'
        (editor or edit_without_text)(original, final)
        content = final.read_bytes()
        require(24 <= len(content) < MAX_OUTPUT and content[4:8] == b'ftyp', 'invalid_clean_edit')
    sha = hashlib.sha256(content).hexdigest()
    require(sha != OLD_SHA and not any(f.get('sha256') == sha for f in catalog['items']), 'duplicate_clean_edit')
    revised = now()
    (archiver or merge)(site, [(content, MODEL)], {'id': run_id, 'updated_at': revised}, REPOSITORY)
    catalog = read(catalog_path)
    target = next(f for f in catalog['items'] if f['sha256'] == sha)
    preserved = {k: v for k, v in clear_overlays(old).items()
                 if k not in ('id', 'sha256', 'video_path', 'poster_path', 'bytes', 'duration', 'resolution',
                              'aspect_ratio', 'workflow_url', 'hidden', 'superseded_by')}
    target.update(preserved, bytes=len(content), subtitles=False, text_overlay=False, revised_at=revised,
                  supersedes=OLD_ID, edit_method='original_provider_video_without_text',
                  generation_workflow_url=old.get('workflow_url'), source_original_sha256=source_sha)
    # Keep both generation timestamps from the original film: this is an edit,
    # not a newly generated film or another entry against today's daily quota.
    target['created_at'] = old['created_at']
    target['generated_at'] = old.get('generated_at') or old['created_at']
    prior = next(f for f in catalog['items'] if f['id'] == OLD_ID)
    prior.update(hidden=True, superseded_by=target['id'], superseded_at=revised,
                 superseded_reason='subtitles_removed')
    catalog['updated_at'] = revised
    version = {k: copy.deepcopy(row.get(k)) for k in ('video_path', 'poster_path', 'sha256', 'approval', 'revision')}
    row.setdefault('previous_versions', []).append(dict(version, id=OLD_ID, superseded_at=revised))
    row.update(video_path=target['video_path'], poster_path=target['poster_path'], sha256=sha,
               approval={'status': 'pending'}, status='pending_review', stage='review', error_code='',
               message='Matthew 无字幕成片已恢复，文案和标签单独保留，等待重新审核。',
               subtitles=False, text_overlay=False, revised_at=revised,
               shots=clear_overlays(row).get('shots', []))
    if isinstance(row.get('agent_plan'), dict):
        row['agent_plan'] = clear_overlays(row['agent_plan'])
    row['subtitle_recovery'] = {'request_id': REQUEST_ID, 'remote_id': REMOTE_ID, 'source_film_id': OLD_ID,
                                'source_sha256': OLD_SHA, 'original_sha256': source_sha, 'revised_at': revised,
                                'workflow_url': target['workflow_url'], 'generation_submitted': False}
    touch(row)
    temporary = catalog_path.with_suffix('.tmp')
    temporary.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(catalog_path)
    save(document)  # The queue, manifest and both archived files are one checkpoint.
    return {'changed': True, 'sha256': sha, 'video_path': target['video_path'],
            'original_sha256': source_sha, 'revised_at': revised}


def main():
    require(os.environ.get('GITHUB_ACTIONS') == 'true'
            and os.environ.get('GITHUB_REPOSITORY') == REPOSITORY
            and os.environ.get('GITHUB_REF') == 'refs/heads/main'
            and os.environ.get('GITHUB_EVENT_NAME') in ('push', 'workflow_dispatch')
            and os.environ.get('PIPELINE_PERSIST') == 'true', 'cloud_only')
    changed = False
    def save(document):
        nonlocal changed
        checkpoint(document)
        changed = True
    try:
        result = recover(read(STATE), read(SITE / REQUEST_PATH), SITE, os.environ.get('GITHUB_RUN_ID', ''), save)
        print(json.dumps(dict(result, generation_submitted=False)))
    finally:
        if os.environ.get('GITHUB_OUTPUT'):
            with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
                output.write('changed=' + str(changed).lower() + '\n')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(json.dumps({'status': 'recovery_stopped', 'code': getattr(exc, 'code', 'recovery_failed'),
                          'generation_submitted': False}))
        sys.exit(1)
